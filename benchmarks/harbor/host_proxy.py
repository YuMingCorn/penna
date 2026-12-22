"""Lightweight streaming HTTP proxy for Docker-to-host model server access.

Forwards http://0.0.0.0:18080/* -> http://127.0.0.1:8080/* while rewriting
the Host header to `127.0.0.1:8080` so local servers that enforce localhost
Host checks (e.g. Strata / llama-swap) accept requests from Harbor Docker
containers via `http://host.docker.internal:18080/v1`.
"""

from __future__ import annotations

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8080


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None

        headers: dict[str, str] = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in ("host", "connection", "proxy-connection", "keep-alive", "transfer-encoding"):
                continue
            headers[k] = v
        headers["Host"] = f"{UPSTREAM_HOST}:{UPSTREAM_PORT}"
        headers["Connection"] = "close"

        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=600)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            is_chunked = False
            for k, v in resp.getheaders():
                lk = k.lower()
                if lk in ("connection", "keep-alive", "proxy-connection"):
                    continue
                if lk == "transfer-encoding" and "chunked" in v.lower():
                    is_chunked = True
                    continue
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()

            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            _ = is_chunked
        except Exception as exc:
            msg = f"Proxy error: {exc}\n".encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(msg)
        finally:
            conn.close()

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_OPTIONS = _forward
    do_HEAD = _forward


def main() -> None:
    parser = argparse.ArgumentParser(description="Docker host proxy for local model endpoint")
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=18080)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, default=8080)
    args = parser.parse_args()

    global UPSTREAM_HOST, UPSTREAM_PORT
    UPSTREAM_HOST = args.upstream_host
    UPSTREAM_PORT = args.upstream_port

    srv = ThreadingHTTPServer((args.listen_host, args.listen_port), _ProxyHandler)
    print(
        f"[host_proxy] listening on http://{args.listen_host}:{args.listen_port} -> "
        f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
