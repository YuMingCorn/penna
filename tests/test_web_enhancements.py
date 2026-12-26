from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from penna.config.defaults import CONSTANTS, constant_overrides, set_constant_overrides
from penna.context.session import Session
from penna.runtime.agent.agent import Agent
from penna.runtime.core.executor import StreamingToolExecutor
from penna.runtime.subagent.runner import _bg_tool_context
from penna.tools import ToolContext, default_tools
from penna.tools.base import CallCounter
from penna.tools.bash import JobManager
from penna.tools.web import WEB_FETCH_ACCEPT
from penna.tools.web_search import (
    SearchConfig,
    SearchError,
    SearchQuery,
    domain_matches,
    parse_search_query,
    web_search_tool,
)


class _QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        _ = (format, args)


def _ctx(tmp_path: Path, counter: CallCounter | None = None) -> ToolContext:
    return ToolContext(tmp_path, "lead", JobManager(), web_search_counter=counter)


def test_webfetch_sends_markdown_accept_and_preserves_markdown_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    seen_accept: list[str] = []
    md_payload = "# Title\n\n- Keep **bold** and [link](https://example.com)\n- Raw tag: <div>literal</div>\n\n```py\nx = 1\n```\n"
    html_payload = "<html><head><title>Ignored</title><script>alert(1)</script></head><body><h1>Heading</h1><p>Hello <b>world</b></p></body></html>"

    class Handler(_QuietHandler):
        def do_GET(self) -> None:
            seen_accept.append(self.headers.get("Accept", ""))
            if self.path == "/md":
                body = md_payload.encode("utf-8")
                ctype = "text/markdown; charset=utf-8"
            elif self.path == "/xmd":
                body = md_payload.encode("utf-8")
                ctype = "TEXT/X-MARKDOWN; charset=utf-8; title=\"not html\""
            else:
                body = html_payload.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    webfetch = default_tools().get("WebFetch")
    assert webfetch is not None
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        md_out = asyncio.run(webfetch.run({"url": f"{base}/md"}, _ctx(tmp_path)))
        xmd_out = asyncio.run(webfetch.run({"url": f"{base}/xmd"}, _ctx(tmp_path)))
        html_out = asyncio.run(webfetch.run({"url": f"{base}/html"}, _ctx(tmp_path)))
    finally:
        server.shutdown()
        server.server_close()

    assert seen_accept == [WEB_FETCH_ACCEPT, WEB_FETCH_ACCEPT, WEB_FETCH_ACCEPT]
    assert not md_out.is_error
    assert md_out.content.endswith(md_payload)
    assert "<div>literal</div>" in md_out.content
    assert not xmd_out.is_error
    assert xmd_out.content.endswith(md_payload)
    assert not html_out.is_error
    assert "Heading" in html_out.content
    assert "Hello world" in html_out.content
    assert "<h1>" not in html_out.content
    assert "alert(1)" not in html_out.content


def test_parse_search_query_normalizes_and_merges_domains() -> None:
    q = parse_search_query(
        {
            "query": "python docs",
            "domains": ["  HTTPS://Docs.Python.Org/3/library/?x=1  ", ".python.org."],
            "allowed_domains": ["python.org", "HTTP://PEPS.python.org/pep-0008/#intro"],
        }
    )
    assert q.allowed_domains == ("docs.python.org", "python.org", "peps.python.org")
    assert q.domains == q.allowed_domains
    assert q.effective_allowed_domains == ("docs.python.org", "python.org", "peps.python.org")
    assert q.blocked_domains == ()


@pytest.mark.parametrize(
    "args",
    [
        {"query": "q", "allowed_domains": ["python.org"], "blocked_domains": ["spam.org"]},
        {"query": "q", "domains": ["python.org"], "blocked_domains": ["spam.org"]},
    ],
)
def test_web_search_rejects_allowed_and_blocked_domains_together(
    tmp_path: Path, args: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="cannot specify both allowed_domains and blocked_domains"):
        parse_search_query(args)

    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"results": []})

    tool = web_search_tool(
        SearchConfig(provider="searxng", base_url="http://searx.local:8080"),
        transport=httpx.MockTransport(handler),
    )
    out = asyncio.run(tool.run(args, _ctx(tmp_path)))
    assert out.is_error
    assert "cannot specify both allowed_domains and blocked_domains" in out.content
    assert calls == 0


def test_search_query_direct_construction_rejects_mutual_exclusion() -> None:
    with pytest.raises(SearchError, match="cannot specify both allowed_domains and blocked_domains"):
        SearchQuery(query="q", allowed_domains=("python.org",), blocked_domains=("spam.org",))
    with pytest.raises(SearchError, match="cannot specify both allowed_domains and blocked_domains"):
        SearchQuery(query="q", domains=("python.org",), blocked_domains=("spam.org",))


@pytest.mark.parametrize(
    "bad_domain",
    [
        "",
        "   ",
        ".",
        "localhost",
        "bad domain.com",
        "python.org:443",
        "https://python.org:8443/path",
        "python..org",
        "..python.org",
        "*.python.org",
        "-bad.example.com",
        "bad-.example.com",
        "bad_label.example.com",
        "ftp://python.org",
        "user@python.org",
        "python.org\\path",
    ],
)
def test_parse_search_query_rejects_invalid_domains(bad_domain: str) -> None:
    with pytest.raises(ValueError, match="invalid domain filter"):
        parse_search_query({"query": "test", "allowed_domains": [bad_domain]})
    with pytest.raises(ValueError, match="invalid domain filter"):
        parse_search_query({"query": "test", "blocked_domains": [bad_domain]})


def test_domain_matches_prevents_suffix_spoofing() -> None:
    assert domain_matches("https://python.org/downloads", "python.org")
    assert domain_matches("https://docs.python.org/3/", "python.org")
    assert domain_matches("https://a.b.python.org.:443/x", "python.org")
    assert not domain_matches("https://evilpython.org/3/", "python.org")
    assert not domain_matches("https://python.org.evil.com/", "python.org")
    assert not domain_matches("not-a-valid-url", "python.org")


def _provider_config(provider: str) -> SearchConfig:
    if provider == "searxng":
        return SearchConfig(provider="searxng", base_url="http://searx.local:8080")
    return SearchConfig(provider=provider, api_key="test-key-1234567890")


def _provider_payload(provider: str, entries: list[tuple[str, str]]) -> dict[str, object]:
    if provider == "brave":
        return {
            "type": "search",
            "web": {
                "results": [
                    {"title": title, "url": url, "description": f"snippet for {title}"}
                    for title, url in entries
                ]
            },
        }
    return {
        "results": [
            {"title": title, "url": url, "content": f"snippet for {title}", "text": f"snippet for {title}"}
            for title, url in entries
        ]
    }


@pytest.mark.parametrize("provider", ["searxng", "brave", "tavily", "exa"])
def test_allowed_domains_post_filtering_and_no_starvation_across_all_providers(
    tmp_path: Path, provider: str
) -> None:
    captured: list[httpx.Request] = []
    raw_entries = [
        ("Spoofed Suffix", "https://evilpython.org/trap"),
        ("Wrong Domain 1", "https://other1.example/a"),
        ("Wrong Domain 2", "https://other2.example/b"),
        ("Wrong Domain 3", "https://other3.example/c"),
        ("Exact Python", "https://python.org/about"),
        ("Docs Subdomain", "https://docs.python.org/3/"),
        ("Extra Python", "https://peps.python.org/pep-0008/"),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json=_provider_payload(provider, raw_entries))

    tool = web_search_tool(_provider_config(provider), transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run(
            {"query": "python typing", "max_results": 2, "allowed_domains": ["python.org"]},
            _ctx(tmp_path),
        )
    )

    assert not out.is_error
    assert f"[{provider}] 2 result(s)" in out.content
    assert "Exact Python" in out.content
    assert "Docs Subdomain" in out.content
    assert "Spoofed Suffix" not in out.content
    assert "Wrong Domain" not in out.content
    assert "Extra Python" not in out.content

    req = captured[0]
    if provider == "tavily":
        assert json.loads(req.content.decode())["include_domains"] == ["python.org"]
    elif provider == "exa":
        assert json.loads(req.content.decode())["includeDomains"] == ["python.org"]


@pytest.mark.parametrize("provider", ["searxng", "brave", "tavily", "exa"])
def test_blocked_domains_post_filtering_across_all_providers(tmp_path: Path, provider: str) -> None:
    captured: list[httpx.Request] = []
    raw_entries = [
        ("Blocked Root", "https://spam.org/ad"),
        ("Blocked Sub", "https://click.spam.org/ad2"),
        ("Not Blocked Suffix", "https://notspam.org/article"),
        ("Clean Site", "https://good.org/guide"),
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json=_provider_payload(provider, raw_entries))

    tool = web_search_tool(_provider_config(provider), transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run(
            {"query": "clean guide", "max_results": 5, "blocked_domains": ["spam.org"]},
            _ctx(tmp_path),
        )
    )

    assert not out.is_error
    assert f"[{provider}] 2 result(s)" in out.content
    assert "Not Blocked Suffix" in out.content
    assert "Clean Site" in out.content
    assert "Blocked Root" not in out.content
    assert "Blocked Sub" not in out.content

    req = captured[0]
    if provider == "tavily":
        assert json.loads(req.content.decode())["exclude_domains"] == ["spam.org"]
    elif provider == "exa":
        assert json.loads(req.content.decode())["excludeDomains"] == ["spam.org"]


def test_web_search_session_limit_constant_registered() -> None:
    spec = CONSTANTS["WEB_SEARCH_SESSION_LIMIT"]
    assert spec.default == 200
    assert spec.minimum == 0
    assert spec.group == "tools"


def test_web_search_session_limit_enforced_shared_reset_and_disabled_at_zero(
    tmp_path: Path,
) -> None:
    saved = constant_overrides()
    http_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(
            200,
            json={"results": [{"title": f"Hit {http_calls}", "url": f"https://example.org/{http_calls}"}]},
        )

    tool = web_search_tool(
        SearchConfig(provider="searxng", base_url="http://searx.local:8080"),
        transport=httpx.MockTransport(handler),
    )

    lead = Agent.create(tmp_path, None, Session(tmp_path / "s1.jsonl"))
    child = lead.spawn_child("sub-1")
    assert child.services.web_search_counter is lead.services.web_search_counter

    lead_exec = StreamingToolExecutor(lead.scope.tools, lead, lead.services.hooks)
    child_exec = StreamingToolExecutor(child.scope.tools, child, child.services.hooks)
    bg_ctx = _bg_tool_context(lead, "tc_bg_1")
    assert lead_exec.tctx.web_search_counter is lead.services.web_search_counter
    assert child_exec.tctx.web_search_counter is lead.services.web_search_counter
    assert bg_ctx.web_search_counter is lead.services.web_search_counter

    try:
        set_constant_overrides({**saved, "WEB_SEARCH_SESSION_LIMIT": 2})

        bad = asyncio.run(
            tool.run(
                {"query": "bad", "allowed_domains": ["a.org"], "blocked_domains": ["b.org"]},
                lead_exec.tctx,
            )
        )
        assert bad.is_error
        assert http_calls == 0
        assert lead.services.web_search_counter.count == 0

        r1 = asyncio.run(tool.run({"query": "first"}, lead_exec.tctx))
        r2 = asyncio.run(tool.run({"query": "second"}, child_exec.tctx))
        assert not r1.is_error
        assert not r2.is_error
        assert http_calls == 2

        r3 = asyncio.run(tool.run({"query": "third"}, bg_ctx))
        assert r3.is_error
        assert "limit reached (2 calls)" in r3.content
        assert http_calls == 2

        lead.adopt_session(Session(tmp_path / "s2.jsonl"))
        assert lead.services.web_search_counter.count == 0
        r4 = asyncio.run(tool.run({"query": "after reset"}, lead_exec.tctx))
        assert not r4.is_error
        assert http_calls == 3

        set_constant_overrides({**saved, "WEB_SEARCH_SESSION_LIMIT": 0})
        for idx in range(5):
            ok = asyncio.run(tool.run({"query": f"unlimited {idx}"}, lead_exec.tctx))
            assert not ok.is_error
        assert http_calls == 8
    finally:
        set_constant_overrides(saved)
