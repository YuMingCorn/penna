from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager

WEB_FETCH = default_tools().get("WebFetch")


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def serve(handler_class):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def servers(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")

    class Elsewhere(QuietHandler):
        def do_GET(self):
            body = b"BODY-FROM-A-HOST-NO-RULE-ALLOWS"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    elsewhere = serve(Elsewhere)

    class Redirecting(QuietHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{elsewhere.server_port}/")
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirecting = serve(Redirecting)
    yield redirecting, elsewhere
    for server in (redirecting, elsewhere):
        server.shutdown()
        server.server_close()


@pytest.mark.xfail(strict=True, reason="WebFetch follows redirects, so an allowed domain can lead it to a host that no "
                                       "permission rule has seen; the fix belongs in tools/web.py")
def test_a_redirect_cannot_lead_webfetch_outside_the_allowed_domain(tmp_path, servers):
    redirecting, _ = servers
    url = f"http://127.0.0.1:{redirecting.server_port}/"
    engine = PermissionEngine.from_strings(allow=["WebFetch(domain:127.0.0.1)"])
    assert engine.check(CheckScope("default", tmp_path), WEB_FETCH, {"url": url}).verdict == "allow"

    result = asyncio.run(WEB_FETCH.run({"url": url}, ToolContext(tmp_path, "lead", JobManager())))

    assert "BODY-FROM-A-HOST-NO-RULE-ALLOWS" not in result.content
