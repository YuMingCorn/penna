"""giga 啟動效能量測（不連真模型、不花錢）。用法：python scripts/bench_startup.py [repo] [N]

每個項目跑 N 次、交錯執行，回報中位數／最小／最大毫秒、錯誤數與載入的模組數：
  import_app : python -c "import agent_harness.cli.app"
  help       : python -m agent_harness --help
  config     : python -m agent_harness config list --trust   (no model)
  print_stub : python -m agent_harness -p hi against a local stub OpenAI server
也印出原始碼行數（agent_harness/ 不含 tests）。環境變數：
  STUB_LATENCY_MS  假伺服器每個請求的延遲（模擬遠端端點）；/props 與 /api/tags 回 404
  BENCH_ONLY       只跑這些項目，例如 print_stub,help
  BENCH_PY         指定 python（預設 <repo>/.venv/Scripts/python.exe）
"""
from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
N = int(sys.argv[2]) if len(sys.argv) > 2 else 11
PY = os.environ.get("BENCH_PY") or str(REPO / ".venv" / "Scripts" / "python.exe")
LATENCY = float(os.environ.get("STUB_LATENCY_MS", "0")) / 1000


class Stub(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        time.sleep(LATENCY)
        if not self.path.endswith("/models"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"object": "list", "data": [{"id": "stub", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        time.sleep(LATENCY)
        Stub.calls += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in ({"choices": [{"index": 0, "delta": {"role": "assistant", "content": "STUB_OK"}}]},
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}):
            chunk.update({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "stub"})
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main() -> None:
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = Path(tempfile.mkdtemp(prefix="giga_bench_home_"))
    work = Path(tempfile.mkdtemp(prefix="giga_bench_work_"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "OPENAI_"))}
    env.update({"PYTHONPATH": str(REPO), "PYTHONUTF8": "1", "HOME": str(home), "USERPROFILE": str(home), "NO_COLOR": "1",
                "OPENAI_API_KEY": "stub", "AGENT_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "AGENT_MODEL": "stub", "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1"})
    count_mods = "import atexit,sys,os;atexit.register(lambda: os.write(2, ('\\nMODS=%d\\n' % len(sys.modules)).encode()))"
    only = os.environ.get("BENCH_ONLY")
    surfaces = {
        "import_app": [PY, "-c", "import agent_harness.cli.app"],
        "help": [PY, "-m", "agent_harness", "--help"],
        "config": [PY, "-m", "agent_harness", "config", "list", "--trust", "--workdir", str(work)],
        "print_stub": [PY, "-m", "agent_harness", "-p", "hi", "--trust", "--workdir", str(work),
                       "--base-url", f"http://127.0.0.1:{port}/v1", "--model", "stub"],
    }
    if only:
        surfaces = {k: v for k, v in surfaces.items() if k in only.split(",")}
    # warm-up (pyc compile) + correctness check
    errors = {k: 0 for k in surfaces}
    for k, cmd in surfaces.items():
        r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, encoding="utf-8")
        if r.returncode != 0:
            print(f"[warmup] {k} rc={r.returncode}\n{r.stdout[-800:]}\n{r.stderr[-1500:]}")
        if k == "print_stub" and "STUB_OK" not in r.stdout:
            print(f"[warmup] print_stub missing STUB_OK: {r.stdout[-500:]}")
    times = {k: [] for k in surfaces}
    calls_before = Stub.calls
    for _ in range(N):
        for k, cmd in surfaces.items():
            t = time.perf_counter()
            r = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, encoding="utf-8")
            times[k].append((time.perf_counter() - t) * 1000)
            if r.returncode != 0 or (k == "print_stub" and "STUB_OK" not in r.stdout):
                errors[k] += 1
    mods = {}
    for k, cmd in surfaces.items():
        c = [cmd[0], "-c", count_mods + ";import runpy,sys;sys.argv=['giga']+" + repr(cmd[3:] if cmd[1] == "-m" else []) +
             (";runpy.run_module('agent_harness', run_name='__main__')" if cmd[1] == "-m" else ";import agent_harness.cli.app")]
        r = subprocess.run(c, cwd=work, env=env, capture_output=True, text=True, encoding="utf-8")
        mods[k] = next((line.split("=")[1] for line in r.stderr.splitlines() if line.startswith("MODS=")), "?")
    srv.shutdown()
    src = [p for p in (REPO / "agent_harness").rglob("*.py") if "tests" not in p.parts]
    lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in src)
    out = {"repo": str(REPO), "latency_ms": LATENCY * 1000, "n": N, "source_lines": lines, "source_files": len(src), "stub_posts": Stub.calls - calls_before}
    for k, v in times.items():
        out[k] = {"median_ms": round(statistics.median(v), 1), "min_ms": round(min(v), 1),
                  "max_ms": round(max(v), 1), "errors": errors[k], "modules": mods[k]}
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
