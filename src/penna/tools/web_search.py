"""Web search providers, query validation, HTTP execution, and WebSearch tool."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlparse, urlsplit

from penna import __version__
from penna.config.defaults import int_constant
from penna.tools.base import CallCounter, Tool, ToolContext, ToolOutput, obj, truncate
from penna.utils.json_text import loads_untrusted
from penna.utils.redact import scrub_error_text

if TYPE_CHECKING:
    import httpx

DEFAULT_SEARCH_RESULTS = 5
MAX_SEARCH_RESULTS = 10
MAX_QUERY_CHARS = 500
MAX_TITLE_CHARS = 200
MAX_URL_CHARS = 500
MAX_DATE_CHARS = 40
MAX_SNIPPET_CHARS = 400
MAX_OUTPUT_CHARS = 8_000
MAX_RESPONSE_BYTES = 2_000_000
MAX_ERROR_SNIPPET_CHARS = 240
DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 60.0
RECENCY_VALUES: tuple[str, ...] = ("day", "week", "month", "year")

_BRAVE_FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
_RECENCY_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DOMAIN_SPLIT_RE = re.compile(r"[/?#]")
_MAX_DOMAIN_LEN = 253
_QueryParams = dict[str, str | int]
_JsonBody = dict[str, object]


class SearchError(ValueError):
    """Explicit failure from search configuration, transport, HTTP status, or response parsing."""


@dataclass(frozen=True)
class SearchQuery:
    query: str
    max_results: int = DEFAULT_SEARCH_RESULTS
    domains: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    recency: str | None = None

    def __post_init__(self) -> None:
        if self.effective_allowed_domains and self.blocked_domains:
            raise SearchError("cannot specify both allowed_domains and blocked_domains")

    @property
    def effective_allowed_domains(self) -> tuple[str, ...]:
        if self.allowed_domains and self.domains:
            if self.allowed_domains is self.domains or self.allowed_domains == self.domains:
                return self.allowed_domains
            return tuple(dict.fromkeys((*self.domains, *self.allowed_domains)))
        return self.allowed_domains or self.domains


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str = ""
    date: str = ""


@dataclass(frozen=True)
class SearchConfig:
    provider: str
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    timeout_s: float = DEFAULT_TIMEOUT_S


class SearchProvider(Protocol):
    name: str
    default_base_url: str
    requires_api_key: bool
    requires_base_url: bool

    def endpoint_url(self, config: SearchConfig) -> str: ...

    def build_request(
        self, query: SearchQuery, config: SearchConfig
    ) -> tuple[str, str, dict[str, str], _QueryParams | None, _JsonBody | None]:
        ...

    def parse_response(self, payload: object, max_results: int) -> list[SearchResult]: ...


def _clean_text(raw: object, limit: int) -> str:
    if raw is None:
        return ""
    text = str(raw).replace("\x00", "")
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _validate_http_url(raw: str, *, label: str) -> str:
    url = raw.strip().rstrip("/")
    if not url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise SearchError(f"{label} must be a valid http(s) URL without whitespace or control characters")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise SearchError(f"{label} is not a valid URL: {exc}") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise SearchError(f"{label} must use http:// or https:// with a valid hostname")
    return url


def _append_path_if_bare(base_url: str, default_path: str) -> str:
    parts = urlsplit(base_url)
    if parts.path in ("", "/"):
        return f"{base_url.rstrip('/')}{default_path}"
    return base_url.rstrip("/")


def _is_http_url(raw: object) -> bool:
    if not isinstance(raw, str):
        return False
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


def _with_domain_filter(
    query: str,
    allowed_domains: tuple[str, ...] = (),
    blocked_domains: tuple[str, ...] = (),
) -> str:
    if allowed_domains:
        clauses = " OR ".join(f"site:{d}" for d in allowed_domains)
        return f"{query} ({clauses})" if len(allowed_domains) > 1 else f"{query} {clauses}"
    if blocked_domains:
        exclusions = " ".join(f"-site:{d}" for d in blocked_domains)
        return f"{query} {exclusions}"
    return query


def domain_matches(url: str, domain: str) -> bool:
    """Return True when url's host equals domain or is a strict subdomain of domain."""
    norm_domain = domain.strip().lower().strip(".")
    if not norm_domain:
        return False
    try:
        raw_host = urlparse(url).hostname
    except ValueError:
        return False
    if not raw_host:
        return False
    host = raw_host.lower().rstrip(".")
    return host == norm_domain or host.endswith("." + norm_domain)


def _filter_results_by_domains(results: list[SearchResult], query: SearchQuery) -> list[SearchResult]:
    allowed = query.effective_allowed_domains
    blocked = query.blocked_domains
    if allowed:
        filtered = [item for item in results if any(domain_matches(item.url, dom) for dom in allowed)]
    elif blocked:
        filtered = [item for item in results if not any(domain_matches(item.url, dom) for dom in blocked)]
    else:
        filtered = results
    return filtered[: query.max_results]


def _parse_entry_list(items: object, *, snippet_keys: tuple[str, ...], date_keys: tuple[str, ...],
                      max_results: int, provider: str) -> list[SearchResult]:
    if not isinstance(items, list):
        raise SearchError(f"{provider} response results must be a list")
    results: list[SearchResult] = []
    for entry in items:
        if not isinstance(entry, dict):
            raise SearchError(f"{provider} returned a non-object result entry")
        raw_url = entry.get("url")
        if not _is_http_url(raw_url):
            continue
        title = _clean_text(entry.get("title") or raw_url, MAX_TITLE_CHARS)
        url = _clean_text(raw_url, MAX_URL_CHARS)
        snippet = ""
        for key in snippet_keys:
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                snippet = _clean_text(val, MAX_SNIPPET_CHARS)
                break
            if isinstance(val, list):
                joined = " ".join(str(x) for x in val if isinstance(x, str) and x.strip())
                if joined.strip():
                    snippet = _clean_text(joined, MAX_SNIPPET_CHARS)
                    break
        date = ""
        for key in date_keys:
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                date = _clean_text(val, MAX_DATE_CHARS)
                break
        results.append(SearchResult(title=title, url=url, snippet=snippet, date=date))
        if len(results) >= max_results:
            break
    return results


def _base_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": f"penna/{__version__}"}
    if extra:
        headers.update(extra)
    return headers


class SearXNGProvider:
    name = "searxng"
    default_base_url = ""
    requires_api_key = False
    requires_base_url = True

    def endpoint_url(self, config: SearchConfig) -> str:
        base = _validate_http_url(config.base_url, label="searxng base_url")
        if urlsplit(base).path.rstrip("/").endswith("/search"):
            return base
        return f"{base}/search"

    def build_request(
        self, query: SearchQuery, config: SearchConfig
    ) -> tuple[str, str, dict[str, str], _QueryParams | None, _JsonBody | None]:
        params: _QueryParams = {
            "q": _with_domain_filter(query.query, query.effective_allowed_domains, query.blocked_domains),
            "format": "json",
        }
        if query.recency:
            params["time_range"] = query.recency
        extra = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else None
        return ("GET", self.endpoint_url(config), _base_headers(extra), params, None)

    def parse_response(self, payload: object, max_results: int) -> list[SearchResult]:
        if not isinstance(payload, dict) or "results" not in payload:
            raise SearchError("searxng response must be a JSON object with a 'results' list")
        return _parse_entry_list(
            payload["results"],
            snippet_keys=("content", "snippet", "description"),
            date_keys=("publishedDate", "published_date", "date"),
            max_results=max_results,
            provider=self.name,
        )


class BraveProvider:
    name = "brave"
    default_base_url = "https://api.search.brave.com/res/v1/web/search"
    requires_api_key = True
    requires_base_url = False

    def endpoint_url(self, config: SearchConfig) -> str:
        if not config.base_url.strip():
            return self.default_base_url
        base = _validate_http_url(config.base_url, label="brave base_url")
        return _append_path_if_bare(base, "/res/v1/web/search")

    def build_request(
        self, query: SearchQuery, config: SearchConfig
    ) -> tuple[str, str, dict[str, str], _QueryParams | None, _JsonBody | None]:
        params: _QueryParams = {
            "q": _with_domain_filter(query.query, query.effective_allowed_domains, query.blocked_domains),
            "count": query.max_results,
        }
        if query.recency:
            params["freshness"] = _BRAVE_FRESHNESS[query.recency]
        headers = _base_headers({"X-Subscription-Token": config.api_key})
        return ("GET", self.endpoint_url(config), headers, params, None)

    def parse_response(self, payload: object, max_results: int) -> list[SearchResult]:
        if not isinstance(payload, dict):
            raise SearchError("brave response must be a JSON object")
        web = payload.get("web")
        if web is None:
            if payload.get("type") == "search":
                return []
            raise SearchError("brave response missing 'web' object")
        if not isinstance(web, dict) or "results" not in web:
            raise SearchError("brave response 'web' must be an object with a 'results' list")
        return _parse_entry_list(
            web["results"],
            snippet_keys=("description", "extra_snippets"),
            date_keys=("page_age", "age"),
            max_results=max_results,
            provider=self.name,
        )


class TavilyProvider:
    name = "tavily"
    default_base_url = "https://api.tavily.com/search"
    requires_api_key = True
    requires_base_url = False

    def endpoint_url(self, config: SearchConfig) -> str:
        if not config.base_url.strip():
            return self.default_base_url
        base = _validate_http_url(config.base_url, label="tavily base_url")
        return _append_path_if_bare(base, "/search")

    def build_request(
        self, query: SearchQuery, config: SearchConfig
    ) -> tuple[str, str, dict[str, str], _QueryParams | None, _JsonBody | None]:
        body: _JsonBody = {
            "query": query.query,
            "max_results": query.max_results,
            "search_depth": "basic",
            "include_raw_content": False,
        }
        allowed = query.effective_allowed_domains
        if allowed:
            body["include_domains"] = list(allowed)
        if query.blocked_domains:
            body["exclude_domains"] = list(query.blocked_domains)
        if query.recency:
            body["time_range"] = query.recency
        headers = _base_headers({
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        })
        return ("POST", self.endpoint_url(config), headers, None, body)

    def parse_response(self, payload: object, max_results: int) -> list[SearchResult]:
        if not isinstance(payload, dict) or "results" not in payload:
            raise SearchError("tavily response must be a JSON object with a 'results' list")
        return _parse_entry_list(
            payload["results"],
            snippet_keys=("content", "snippet"),
            date_keys=("published_date", "publishedDate", "date"),
            max_results=max_results,
            provider=self.name,
        )


class ExaProvider:
    name = "exa"
    default_base_url = "https://api.exa.ai/search"
    requires_api_key = True
    requires_base_url = False

    def endpoint_url(self, config: SearchConfig) -> str:
        if not config.base_url.strip():
            return self.default_base_url
        base = _validate_http_url(config.base_url, label="exa base_url")
        return _append_path_if_bare(base, "/search")

    def build_request(
        self, query: SearchQuery, config: SearchConfig
    ) -> tuple[str, str, dict[str, str], _QueryParams | None, _JsonBody | None]:
        body: _JsonBody = {
            "query": query.query,
            "numResults": query.max_results,
            "contents": {"text": {"maxCharacters": MAX_SNIPPET_CHARS}},
        }
        allowed = query.effective_allowed_domains
        if allowed:
            body["includeDomains"] = list(allowed)
        if query.blocked_domains:
            body["excludeDomains"] = list(query.blocked_domains)
        if query.recency:
            cutoff = datetime.now(timezone.utc) - timedelta(days=_RECENCY_DAYS[query.recency])
            body["startPublishedDate"] = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
        headers = _base_headers({
            "Content-Type": "application/json",
            "x-api-key": config.api_key,
        })
        return ("POST", self.endpoint_url(config), headers, None, body)

    def parse_response(self, payload: object, max_results: int) -> list[SearchResult]:
        if not isinstance(payload, dict) or "results" not in payload:
            raise SearchError("exa response must be a JSON object with a 'results' list")
        return _parse_entry_list(
            payload["results"],
            snippet_keys=("text", "highlights", "summary"),
            date_keys=("publishedDate", "published_date", "date"),
            max_results=max_results,
            provider=self.name,
        )


SEARCH_PROVIDERS: dict[str, SearchProvider] = {
    p.name: p
    for p in (SearXNGProvider(), BraveProvider(), TavilyProvider(), ExaProvider())
}


def register_search_provider(provider: SearchProvider) -> None:
    name = (provider.name or "").strip().lower()
    if not name:
        raise SearchError("search provider name cannot be empty")
    SEARCH_PROVIDERS[name] = provider


def get_search_provider(name: str) -> SearchProvider:
    key = (name or "").strip().lower()
    provider = SEARCH_PROVIDERS.get(key)
    if provider is None:
        supported = ", ".join(sorted(SEARCH_PROVIDERS))
        raise SearchError(f"unknown search provider {name!r}; supported providers: {supported}")
    return provider


def _validate_provider_config(config: SearchConfig) -> SearchProvider:
    provider = get_search_provider(config.provider)
    if provider.requires_base_url and not config.base_url.strip():
        raise SearchError(f"search provider {provider.name!r} requires base_url")
    if provider.requires_api_key and not config.api_key.strip():
        raise SearchError(f"search provider {provider.name!r} requires api_key")
    if config.timeout_s <= 0 or config.timeout_s > MAX_TIMEOUT_S:
        raise SearchError(f"search timeout_s must be in (0, {MAX_TIMEOUT_S:g}], got {config.timeout_s!r}")
    return provider


def validate_search_config(config: SearchConfig) -> str:
    """Validate search provider configuration and return its resolved endpoint URL."""
    return _validate_provider_config(config).endpoint_url(config)


def search_endpoint_host(config: SearchConfig) -> str:
    """Return the lowercase hostname for permission checks, or empty string if unresolvable."""
    try:
        endpoint = get_search_provider(config.provider).endpoint_url(config)
    except SearchError:
        return ""
    return (urlparse(endpoint).hostname or "").lower()


def _parse_domain(raw: object, *, field_name: str = "domains") -> str:
    if not isinstance(raw, str):
        raise SearchError(f"{field_name} entries must be strings")
    dom = raw.strip().lower()
    if not dom or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in dom):
        raise SearchError(f"invalid domain filter: {raw!r}")
    if "://" in dom:
        scheme, rest = dom.split("://", 1)
        if scheme not in ("http", "https"):
            raise SearchError(f"invalid domain filter: {raw!r}")
        dom = rest
    dom = _DOMAIN_SPLIT_RE.split(dom, maxsplit=1)[0]
    if not dom or "@" in dom or ":" in dom or ".." in dom:
        raise SearchError(f"invalid domain filter: {raw!r}")
    dom = dom.strip(".")
    if not dom or len(dom) > _MAX_DOMAIN_LEN or "." not in dom:
        raise SearchError(f"invalid domain filter: {raw!r}")
    labels = dom.split(".")
    if any(not _DOMAIN_LABEL_RE.match(label) for label in labels):
        raise SearchError(f"invalid domain filter: {raw!r}")
    return dom


def _parse_domain_list(raw: object, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SearchError(f"{field_name} must be a list of domain strings")
    return tuple(dict.fromkeys(_parse_domain(item, field_name=field_name) for item in raw))


def parse_search_query(args: Mapping[str, object]) -> SearchQuery:
    raw_query = args.get("query")
    if not isinstance(raw_query, str):
        raise SearchError("query must be a string")
    query = raw_query.replace("\x00", "").strip()
    if not query:
        raise SearchError("query is required")
    if len(query) > MAX_QUERY_CHARS:
        raise SearchError(f"query exceeds maximum length of {MAX_QUERY_CHARS} characters")

    raw_max = args.get("max_results", DEFAULT_SEARCH_RESULTS)
    if raw_max is None:
        max_results = DEFAULT_SEARCH_RESULTS
    elif isinstance(raw_max, bool) or not isinstance(raw_max, int):
        raise SearchError("max_results must be an integer")
    else:
        max_results = max(1, min(MAX_SEARCH_RESULTS, raw_max))

    legacy_domains = _parse_domain_list(args.get("domains"), field_name="domains")
    explicit_allowed = _parse_domain_list(args.get("allowed_domains"), field_name="allowed_domains")
    allowed_domains = tuple(dict.fromkeys((*legacy_domains, *explicit_allowed)))
    blocked_domains = _parse_domain_list(args.get("blocked_domains"), field_name="blocked_domains")
    if allowed_domains and blocked_domains:
        raise SearchError("cannot specify both allowed_domains and blocked_domains")

    raw_recency = args.get("recency")
    recency: str | None = None
    if raw_recency is not None and str(raw_recency).strip() != "":
        candidate = str(raw_recency).strip().lower()
        if candidate not in RECENCY_VALUES:
            raise SearchError(f"recency must be one of {', '.join(RECENCY_VALUES)}, got {raw_recency!r}")
        recency = candidate

    return SearchQuery(
        query=query,
        max_results=max_results,
        domains=allowed_domains,
        allowed_domains=allowed_domains,
        blocked_domains=blocked_domains,
        recency=recency,
    )


def format_search_results(
    provider: str,
    query: str,
    results: list[SearchResult],
    *,
    known_secrets: tuple[str, ...] = (),
) -> str:
    safe_query = _clean_text(query, MAX_QUERY_CHARS)
    if not results:
        text = f"[{provider}] No results for {safe_query!r}"
        return scrub_error_text(text, known_secrets)
    lines = [f"[{provider}] {len(results)} result(s) for {safe_query!r}"]
    for idx, item in enumerate(results, 1):
        lines.append("")
        lines.append(f"{idx}. {item.title}")
        lines.append(f"   URL: {item.url}")
        if item.date:
            lines.append(f"   Date: {item.date}")
        if item.snippet:
            lines.append(f"   Snippet: {item.snippet}")
    text = truncate("\n".join(lines), MAX_OUTPUT_CHARS)
    return scrub_error_text(text, known_secrets)


async def read_capped(response: httpx.Response, limit: int = MAX_RESPONSE_BYTES) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        room = limit - size
        chunks.append(chunk[:room])
        size += len(chunks[-1])
        if len(chunk) > room:
            return b"".join(chunks), True
    return b"".join(chunks), False


async def run_search(
    query: SearchQuery,
    config: SearchConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[SearchResult]:
    import httpx

    provider = _validate_provider_config(config)
    method, url, headers, params, body = provider.build_request(query, config)
    secrets = (config.api_key,) if config.api_key else ()
    try:
        async with asyncio.timeout(config.timeout_s):
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=config.timeout_s,
                transport=transport,
            ) as client:
                async with client.stream(method, url, headers=headers, params=params, json=body) as resp:
                    if resp.is_redirect:
                        raise SearchError(
                            f"{provider.name} returned redirect status {resp.status_code}; redirects are not followed"
                        )
                    raw, cut_off = await read_capped(resp)
                    status = resp.status_code
    except TimeoutError as exc:
        raise SearchError(f"{provider.name} request timed out after {config.timeout_s:g}s") from exc
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise SearchError(scrub_error_text(f"{provider.name} request failed: {exc}", secrets)) from exc

    if cut_off:
        raise SearchError(f"{provider.name} response exceeded {MAX_RESPONSE_BYTES} bytes")
    text = raw.decode("utf-8", errors="replace").replace("\x00", "")
    if status >= 400:
        detail = _clean_text(text, MAX_ERROR_SNIPPET_CHARS)
        msg = f"{provider.name} returned HTTP {status}" + (f": {detail}" if detail else "")
        raise SearchError(scrub_error_text(msg, secrets))
    try:
        payload = loads_untrusted(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SearchError(scrub_error_text(f"{provider.name} returned invalid JSON: {exc}", secrets)) from exc
    has_domain_filter = bool(query.effective_allowed_domains or query.blocked_domains)
    parse_limit = max(query.max_results * 5, 50) if has_domain_filter else query.max_results
    parsed = provider.parse_response(payload, parse_limit)
    return _filter_results_by_domains(parsed, query)


def web_search_tool(
    config: SearchConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    defer: bool = False,
) -> Tool:
    secrets = (config.api_key,) if config.api_key else ()
    provider_label = (config.provider or "").strip().lower() or "unconfigured"
    fallback_counter = CallCounter()

    async def _run(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
        try:
            query = parse_search_query(args)
        except SearchError as exc:
            return ToolOutput(f"Error: {scrub_error_text(str(exc), secrets)}", is_error=True)
        limit = int_constant("WEB_SEARCH_SESSION_LIMIT")
        counter = ctx.web_search_counter if ctx.web_search_counter is not None else fallback_counter
        allowed, _count = counter.try_consume(limit)
        if not allowed:
            return ToolOutput(f"Error: WebSearch session limit reached ({limit} calls).", is_error=True)
        try:
            results = await run_search(query, config, transport=transport)
        except SearchError as exc:
            return ToolOutput(f"Error: {scrub_error_text(str(exc), secrets)}", is_error=True)
        return ToolOutput(format_search_results(provider_label, query.query, results, known_secrets=secrets))

    return Tool(
        name="WebSearch",
        description=(
            f"Search the web via {provider_label} and return concise structured results "
            "(title, url, date, snippet). Use WebFetch to read a full page."
        ),
        parameters=obj(
            {
                "query": {"type": "string", "description": "Search query string."},
                "max_results": {
                    "type": "integer",
                    "description": f"Maximum results to return (default {DEFAULT_SEARCH_RESULTS}, capped at {MAX_SEARCH_RESULTS}).",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_RESULTS,
                },
                "allowed_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to include (cannot be combined with blocked_domains).",
                },
                "blocked_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to exclude (cannot be combined with allowed_domains).",
                },
                "domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Legacy alias for allowed_domains (cannot be combined with blocked_domains).",
                },
                "recency": {
                    "type": "string",
                    "enum": list(RECENCY_VALUES),
                    "description": "Optional recency filter: day, week, month, or year.",
                },
            },
            ["query"],
        ),
        run=_run,
        kind="web",
        read_only=True,
        auto_allow=False,
        defer=defer,
        target_host=lambda _args: search_endpoint_host(config),
    )
