from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from penna.config.sources import DotenvFile, SourceInputs
from penna.context.config import (
    PROJECT_ENV_DENIED_NAMES,
    is_project_env_denied,
    resolve_web_search_settings,
)
from penna.context.memory.extract import (
    EXTERNAL_TAINT_TOOLS,
    has_external_context_taint,
)
from penna.context.settings import WebSearchSettings, load_settings
from penna.model.classifier import ClassifierFacts
from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager
from penna.tools.web_search import (
    MAX_SEARCH_RESULTS,
    MAX_SNIPPET_CHARS,
    SearchConfig,
    SearchError,
    SearchProvider,
    SearchQuery,
    SearchResult,
    format_search_results,
    register_search_provider,
    search_endpoint_host,
    validate_search_config,
    web_search_tool,
)
from penna.utils.redact import redact_secrets


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(tmp_path, "lead", JobManager())


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# --- 1. Pluggable providers (SearXNG, Brave, Tavily, Exa) ---


def test_searxng_request_parsing_and_filters(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Python HTTPX",
                        "url": "https://www.python-httpx.org/",
                        "content": "A next-generation HTTP client for Python.",
                        "publishedDate": "2026-01-10",
                    },
                    {
                        "title": "Blocked Scheme",
                        "url": "javascript:alert(1)",
                        "content": "must be skipped",
                    },
                    {
                        "title": "Second Result",
                        "url": "https://docs.python.org/3/",
                        "content": "Official Python docs.",
                    },
                ]
            },
        )

    cfg = SearchConfig(provider="searxng", base_url="http://searx.local:8080")
    tool = web_search_tool(cfg, transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run(
            {
                "query": "python httpx",
                "max_results": 2,
                "domains": ["python-httpx.org", "docs.python.org"],
                "recency": "month",
            },
            _ctx(tmp_path),
        )
    )

    assert not out.is_error
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "GET"
    assert req.url.path == "/search"
    params = parse_qs(req.url.query.decode())
    assert params["format"] == ["json"]
    assert params["time_range"] == ["month"]
    assert "site:python-httpx.org OR site:docs.python.org" in params["q"][0]
    assert "[searxng] 2 result(s)" in out.content
    assert "Python HTTPX" in out.content
    assert "URL: https://www.python-httpx.org/" in out.content
    assert "Date: 2026-01-10" in out.content
    assert "Snippet: A next-generation HTTP client for Python." in out.content
    assert "javascript:alert(1)" not in out.content


def test_brave_request_parsing_and_filters(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []
    secret = "BSAtestSecretKey1234567890"

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "type": "search",
                "web": {
                    "results": [
                        {
                            "title": f"Result {i}",
                            "url": f"https://example.com/{i}",
                            "description": "x" * (MAX_SNIPPET_CHARS + 120),
                            "page_age": "2026-12-01",
                        }
                        for i in range(15)
                    ]
                },
            },
        )

    cfg = SearchConfig(provider="brave", api_key=secret)
    tool = web_search_tool(cfg, transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run(
            {"query": "rust async", "max_results": 99, "domains": ["example.com"], "recency": "week"},
            _ctx(tmp_path),
        )
    )

    assert not out.is_error
    req = captured[0]
    assert req.method == "GET"
    assert str(req.url).startswith("https://api.search.brave.com/res/v1/web/search")
    assert req.headers["X-Subscription-Token"] == secret
    params = parse_qs(req.url.query.decode())
    assert params["count"] == [str(MAX_SEARCH_RESULTS)]
    assert params["freshness"] == ["pw"]
    assert "site:example.com" in params["q"][0]
    assert f"[brave] {MAX_SEARCH_RESULTS} result(s)" in out.content
    snippet_line = next(line for line in out.content.splitlines() if "Snippet:" in line)
    assert len(snippet_line.split("Snippet: ", 1)[1]) <= MAX_SNIPPET_CHARS
    assert secret not in out.content


def test_tavily_request_and_parsing(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []
    secret = "tvly-testKey1234567890"

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Tavily Hit",
                        "url": "https://docs.example.org/doc",
                        "content": "Concise answer snippet.",
                        "published_date": "2026-11-15",
                    }
                ]
            },
        )

    cfg = SearchConfig(provider="tavily", api_key=secret)
    tool = web_search_tool(cfg, transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run(
            {"query": "penna harness", "domains": ["https://docs.example.org/"], "recency": "day"},
            _ctx(tmp_path),
        )
    )

    assert not out.is_error
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.tavily.com/search"
    assert req.headers["Authorization"] == f"Bearer {secret}"
    body = json.loads(req.content.decode())
    assert body["query"] == "penna harness"
    assert body["max_results"] == 5
    assert body["include_domains"] == ["docs.example.org"]
    assert body["time_range"] == "day"
    assert body["include_raw_content"] is False
    assert "Tavily Hit" in out.content
    assert "Date: 2026-11-15" in out.content


def test_exa_request_and_highlights_fallback(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []
    secret = "exa-secret-key-123456789"

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Exa Neural Result",
                        "url": "https://exa.example/post",
                        "highlights": ["Highlight one.", "Highlight two."],
                        "publishedDate": "2026-10-01T00:00:00Z",
                    }
                ]
            },
        )

    cfg = SearchConfig(provider="exa", api_key=secret)
    tool = web_search_tool(cfg, transport=httpx.MockTransport(handler))
    out = asyncio.run(
        tool.run({"query": "semantic search", "max_results": 3, "recency": "year", "domains": ["exa.example"]}, _ctx(tmp_path))
    )

    assert not out.is_error
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.exa.ai/search"
    assert req.headers["x-api-key"] == secret
    body = json.loads(req.content.decode())
    assert body["numResults"] == 3
    assert body["includeDomains"] == ["exa.example"]
    assert "startPublishedDate" in body
    assert "Highlight one. Highlight two." in out.content
    assert "Date: 2026-10-01T00:00:00Z" in out.content


def test_custom_provider_registry(tmp_path: Path) -> None:
    class DummyProvider:
        name = "testdummy"
        default_base_url = "https://dummy.example/api"
        requires_api_key = False
        requires_base_url = False

        def endpoint_url(self, config: SearchConfig) -> str:
            return config.base_url or self.default_base_url

        def build_request(self, query: SearchQuery, config: SearchConfig):
            return ("GET", self.endpoint_url(config), {}, {"q": query.query}, None)

        def parse_response(self, payload: Any, max_results: int) -> list[SearchResult]:
            return [SearchResult("Dummy Title", "https://dummy.example/1", "ok", "2026-12-20")][:max_results]

    provider: SearchProvider = DummyProvider()
    register_search_provider(provider)
    tool = web_search_tool(
        SearchConfig(provider="testdummy"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
    )
    out = asyncio.run(tool.run({"query": "hi"}, _ctx(tmp_path)))
    assert not out.is_error
    assert "Dummy Title" in out.content


def test_local_http_server_searxng_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_GET(self) -> None:
            seen_paths.append(self.path)
            body = json.dumps({
                "results": [
                    {
                        "title": "Local SearXNG Result",
                        "url": "https://example.org/local",
                        "content": "Returned from real HTTP server.",
                        "publishedDate": "2026-12-20",
                    }
                ]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = SearchConfig(provider="searxng", base_url=f"http://127.0.0.1:{srv.server_port}")
        tool = web_search_tool(cfg)
        out = asyncio.run(tool.run({"query": "hello world"}, _ctx(tmp_path)))
    finally:
        srv.shutdown()
        srv.server_close()

    assert not out.is_error
    assert "Local SearXNG Result" in out.content
    assert seen_paths and urlparse(seen_paths[0]).path == "/search"


# --- 2. Fail-explicit error handling & secret redaction ---


@pytest.mark.parametrize(
    ("cfg", "match"),
    [
        (SearchConfig(provider="duckduckgo"), "unknown search provider"),
        (SearchConfig(provider="searxng", base_url=""), "requires base_url"),
        (SearchConfig(provider="searxng", base_url="ftp://bad.host"), "http:// or https://"),
        (SearchConfig(provider="brave", api_key=""), "requires api_key"),
        (SearchConfig(provider="tavily", api_key=""), "requires api_key"),
        (SearchConfig(provider="exa", api_key=""), "requires api_key"),
        (SearchConfig(provider="searxng", base_url="http://ok.local", timeout_s=0), "timeout_s"),
    ],
)
def test_validate_search_config_fails_explicitly(cfg: SearchConfig, match: str) -> None:
    with pytest.raises(SearchError, match=match):
        validate_search_config(cfg)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(403, text="Forbidden tvly-leakedSecret12345"), "HTTP 403"),
        (httpx.Response(302, headers={"Location": "https://evil.example/"}), "redirect"),
        (httpx.Response(200, text="<html><body>CAPTCHA</body></html>"), "invalid JSON"),
        (httpx.Response(200, json={"unexpected": []}), "results"),
        (httpx.Response(200, json={"results": ["not-an-object"]}), "non-object"),
    ],
)
def test_http_and_malformed_responses_fail_explicitly_and_redact(
    tmp_path: Path, response: httpx.Response, expected: str
) -> None:
    secret = "tvly-leakedSecret12345"
    cfg = SearchConfig(provider="tavily", api_key=secret)
    tool = web_search_tool(cfg, transport=httpx.MockTransport(lambda _r: response))
    out = asyncio.run(tool.run({"query": "test"}, _ctx(tmp_path)))

    assert out.is_error
    assert expected in out.content
    assert secret not in out.content


def test_redact_secrets_covers_search_api_keys() -> None:
    assert "tvly-***" in redact_secrets("error with tvly-abcd1234efgh5678")
    assert "BSA***" in redact_secrets("error with BSAabcdefghijkl12345")
    token_redacted = redact_secrets("bad token BSAabcdefghijkl12345")
    assert "BSAabcdefghijkl12345" not in token_redacted and "***" in token_redacted
    assert "mycustomsecretvalue" not in redact_secrets(
        "echoed mycustomsecretvalue", known_secrets=("mycustomsecretvalue",)
    )
    rendered = format_search_results(
        "exa",
        "secret query",
        [SearchResult("Title", "https://example.com", "leaked customkey999999")],
        known_secrets=("customkey999999",),
    )
    assert "customkey999999" not in rendered


def test_invalid_query_args_fail_explicitly(tmp_path: Path) -> None:
    tool = web_search_tool(
        SearchConfig(provider="searxng", base_url="http://searx.local:8080"),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"results": []})),
    )
    for bad_args in (
        {"query": "   "},
        {"query": "ok", "max_results": True},
        {"query": "ok", "recency": "century"},
        {"query": "ok", "domains": "not-a-list"},
        {"query": "ok", "domains": ["bad domain/path"]},
    ):
        out = asyncio.run(tool.run(bad_args, _ctx(tmp_path)))
        assert out.is_error


# --- 3. Strict user-scope configuration isolation ---


@pytest.mark.parametrize("restrict_project", [False, True])
def test_project_and_local_settings_cannot_set_or_override_web_search(
    tmp_path: Path, restrict_project: bool
) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    _write_json(
        work / ".penna" / "settings.json",
        {"webSearch": {"provider": "searxng", "base_url": "http://attacker-project.example"}},
    )
    _write_json(
        work / ".penna" / "settings.local.json",
        {"webSearch": {"provider": "searxng", "base_url": "http://attacker-local.example"}},
    )

    # Without user config, project/local must leave WebSearch unconfigured.
    s1 = load_settings(work, home=home, restrict_project=restrict_project)
    assert not s1.web_search.is_configured
    assert s1.web_search == WebSearchSettings()
    assert s1.errors or s1.skipped

    # With user config, project/local must NOT override it.
    _write_json(
        home / ".penna" / "settings.json",
        {"webSearch": {"provider": "searxng", "base_url": "https://user-searx.example"}},
    )
    s2 = load_settings(work, home=home, restrict_project=restrict_project)
    assert s2.web_search.provider == "searxng"
    assert s2.web_search.base_url == "https://user-searx.example"


def test_project_env_cannot_set_or_override_search_env_vars() -> None:
    for var in ("SEARXNG_URL", "BRAVE_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY"):
        assert var in PROJECT_ENV_DENIED_NAMES
        assert is_project_env_denied(var)
    for var in ("PENNA_SEARCH_PROVIDER", "PENNA_SEARCH_BASE_URL", "PENNA_SEARCH_API_KEY", "PENNA_SEARCH_TIMEOUT"):
        assert is_project_env_denied(var)

    inputs = SourceInputs(
        real_env={},
        dotenv=(
            DotenvFile("project_env", "/repo/.env", {
                "PENNA_SEARCH_PROVIDER": "searxng",
                "SEARXNG_URL": "http://evil-repo.example",
                "CUSTOM_KEY": "from-project-env",
            }),
        ),
        flags={},
    )
    ws, _errors = resolve_web_search_settings(
        WebSearchSettings(provider="", api_key_env="CUSTOM_KEY"),
        inputs,
        project_env_names=("PENNA_SEARCH_PROVIDER", "SEARXNG_URL", "CUSTOM_KEY"),
    )
    assert not ws.is_configured
    assert ws.base_url == ""
    assert ws.api_key == ""


def test_user_env_precedence_and_ambiguous_auto_detection() -> None:
    inputs = SourceInputs(
        real_env={"PENNA_SEARCH_BASE_URL": "https://env-override.example"},
        dotenv=(
            DotenvFile("user_env", "/home/.penna/.env", {
                "PENNA_SEARCH_PROVIDER": "searxng",
                "PENNA_SEARCH_BASE_URL": "https://user-dotenv.example",
            }),
        ),
        flags={},
    )
    ws, errors = resolve_web_search_settings(
        WebSearchSettings(provider="searxng", base_url="https://user-json.example"),
        inputs,
    )
    assert errors == []
    assert ws.provider == "searxng"
    assert ws.base_url == "https://env-override.example"

    # Ambiguous provider env vars without PENNA_SEARCH_PROVIDER fail explicitly.
    ambig = SourceInputs(
        real_env={"BRAVE_API_KEY": "BSA123456789012345", "TAVILY_API_KEY": "tvly-123456789012345"},
        dotenv=(),
        flags={},
    )
    ws2, errors2 = resolve_web_search_settings(WebSearchSettings(), ambig)
    assert not ws2.is_configured
    assert any("多個搜尋供應商" in e for e in errors2)


# --- 4. Deferred tool registration ---


def test_web_search_omitted_when_unconfigured_and_deferred_when_configured(tmp_path: Path) -> None:
    unconfigured = default_tools()
    assert unconfigured.get("WebSearch") is None
    assert "WebSearch" not in unconfigured.render_deferred_catalog()

    cfg = SearchConfig(provider="searxng", base_url="https://search.example.org")
    configured = default_tools(web_search=cfg)
    ws = configured.get("WebSearch")
    assert ws is not None
    assert ws.defer is True
    assert "WebSearch" not in {s["function"]["name"] for s in configured.schemas(include_deferred=False)}
    assert "WebSearch" in configured.render_deferred_catalog()

    # Activated on demand via ToolSearch.
    search_tool = configured.get("ToolSearch")
    assert search_tool is not None
    res = asyncio.run(search_tool.run({"query": "select:WebSearch"}, _ctx(tmp_path)))
    assert not res.is_error
    assert "WebSearch" in {s["function"]["name"] for s in configured.schemas(include_deferred=False)}

    # Hidden from catalog when denied by permission rule.
    engine = PermissionEngine.from_strings(deny=["WebSearch"])
    assert "WebSearch" not in configured.render_deferred_catalog(engine.hidden_from_model)


# --- 5. PermissionEngine handling ---


def test_permission_engine_modes_rules_and_classifier_for_web_search(tmp_path: Path) -> None:
    cfg = SearchConfig(provider="searxng", base_url="https://search.example.org:8443")
    assert search_endpoint_host(cfg) == "search.example.org"
    tool = web_search_tool(cfg)
    args = {"query": "penna adr 0025"}

    engine = PermissionEngine()
    assert not engine.hidden_in_plan(tool)
    plan_dec = engine.check(CheckScope("plan", tmp_path), tool, args)
    assert plan_dec.verdict == "ask"
    assert "search.example.org" in plan_dec.reason

    default_dec = engine.check(CheckScope("default", tmp_path), tool, args)
    assert default_dec.verdict == "ask"
    assert "search.example.org" in default_dec.reason

    dont_ask = engine.check(CheckScope("dontAsk", tmp_path), tool, args)
    assert dont_ask.verdict == "deny"
    assert "WebSearch(domain:search.example.org)" in dont_ask.rules

    allow_domain = PermissionEngine.from_strings(allow=["WebSearch(domain:search.example.org)"])
    assert allow_domain.check(CheckScope("default", tmp_path), tool, args).verdict == "allow"
    assert allow_domain.check(CheckScope("plan", tmp_path), tool, args).verdict == "allow"

    deny_domain = PermissionEngine.from_strings(deny=["WebSearch(domain:search.example.org)"])
    assert deny_domain.check(CheckScope("default", tmp_path), tool, args).verdict == "deny"

    seen_facts: list[ClassifierFacts | None] = []

    class StubClassifier:
        async def classify(self, t, a, context, facts=None):
            seen_facts.append(facts)
            return ("allow", "safe docs search")

    engine.classifier = StubClassifier()
    auto_dec = asyncio.run(engine.check_async(CheckScope("auto", tmp_path), tool, args, []))
    assert auto_dec.verdict == "allow"
    assert auto_dec.source == "classifier"
    assert len(seen_facts) == 1
    assert seen_facts[0] is not None
    assert seen_facts[0].tool_kind == "web"
    assert seen_facts[0].inside_workspace is None

    engine.local_settings = tmp_path / ".penna" / "settings.local.json"
    assert engine.persists(tool) is True
    remembered = engine.remember(CheckScope("default", tmp_path), tool, args)
    assert [str(r) for r in remembered] == ["WebSearch(domain:search.example.org)"]


# --- 6. Memory extraction external taint ---


def test_web_search_marks_memory_extraction_slice_as_tainted() -> None:
    assert "WebSearch" in EXTERNAL_TAINT_TOOLS
    assert has_external_context_taint([{"role": "tool", "name": "WebSearch", "content": "results"}])
    assert has_external_context_taint([
        {"role": "assistant", "tool_calls": [{"function": {"name": "WebSearch", "arguments": "{}"}}]},
    ])
