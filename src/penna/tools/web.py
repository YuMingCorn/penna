"""WebFetch tool for fetching HTTP URLs and converting HTML responses to plain text."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from penna import __version__
from penna.config.defaults import int_constant
from penna.tools.base import Tool, ToolContext, ToolOutput, obj, truncate
from penna.tools.web_search import read_capped
from penna.utils.documents import looks_binary

if TYPE_CHECKING:
    import httpx

SKIP = {"script", "style", "noscript", "svg"}
HEAD_TAGS = {"html", "head", "title", "meta", "link", "base", "style", "script", "noscript", "template"}
BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0
        self._in_head = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "head":
            self._in_head = True
        elif self._in_head and tag not in HEAD_TAGS:
            self._in_head = False      # HTML5 可以省略 </head>：第一個 body 內容的標籤（含 <body>）就結束 <head>
        if tag in SKIP:
            self._skip += 1
        elif tag in BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._in_head = False
        elif tag in SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and not self._in_head:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    text = "".join(p.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def url_host(args: Mapping[str, object]) -> str:
    return (urlparse(str(args.get("url", ""))).hostname or "").lower()


def _url_origin(raw_url: str) -> tuple[str, str, int | None]:
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return (scheme, host, port)


MAX_REDIRECTS = 5
FETCH_TOTAL_TIMEOUT_S = 30.0
WEB_FETCH_ACCEPT = "text/markdown, text/html;q=0.9, text/plain;q=0.8, */*;q=0.5"
_MARKDOWN_MEDIA_TYPES = frozenset({"text/markdown", "text/x-markdown"})


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _decode(response: httpx.Response, data: bytes) -> str:
    try:
        return data.decode(response.encoding or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


async def _web_fetch(args: dict[str, object], ctx: ToolContext, *, timeout_s: float | None = None) -> ToolOutput:
    import httpx

    url = str(args["url"])
    try:
        parsed_url = urlparse(url)
        scheme = parsed_url.scheme.lower()
        _ = parsed_url.port
    except ValueError as e:
        return ToolOutput(f"Error: {e}", True)
    if scheme not in ("http", "https"):
        return ToolOutput("Error: only http(s) URLs are supported", True)
    total_timeout = FETCH_TOTAL_TIMEOUT_S if timeout_s is None else max(0.05, float(timeout_s))
    try:
        async with asyncio.timeout(total_timeout):
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=30,
                headers={"User-Agent": f"penna/{__version__}", "Accept": WEB_FETCH_ACCEPT},
            ) as client:
                current = url
                for _ in range(MAX_REDIRECTS + 1):
                    async with client.stream("GET", current) as r:
                        location = r.headers.get("location")
                        if not r.is_redirect or not location:
                            data, cut_off = await read_capped(r, int_constant("WEB_FETCH_MAX_BYTES"))
                            break
                    target = str(r.url.join(location))
                    target_scheme = urlparse(target).scheme.lower()
                    leaves_origin = _url_origin(target) != _url_origin(current)
                    if leaves_origin or target_scheme not in ("http", "https"):
                        return ToolOutput(f"[{r.status_code} {current}] redirected to {target}. "
                                          "Not followed: call WebFetch with that URL so it gets its own permission check.")
                    current = target
                else:
                    return ToolOutput(f"Error: more than {MAX_REDIRECTS} redirects", True)
    except TimeoutError:
        return ToolOutput(f"Error: request timed out after {total_timeout:g}s", True)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        return ToolOutput(f"Error: {e}", True)
    ctype = r.headers.get("content-type", "")
    if looks_binary(data):
        return ToolOutput(
            f"Error: [{r.status_code} {current}] returned binary content ({ctype or 'unknown content-type'}, "
            f"{len(data)} bytes); WebFetch shows text only.",
            True,
        )
    text = _decode(r, data)
    nul_count = text.count("\x00")
    if nul_count:
        text = text.replace("\x00", "")
    media_type = _media_type(ctype)
    if media_type in _MARKDOWN_MEDIA_TYPES:
        body = text
    elif "html" in media_type:
        body = html_to_text(text)
    else:
        body = text
    full = f"[{r.status_code} {current}]\n" + body
    if nul_count:
        full += f"\n(stripped {nul_count} NUL byte(s) from response)"
    cut_off_note = f"\n[stopped reading after {int_constant('WEB_FETCH_MAX_BYTES')} bytes]" if cut_off else ""
    raw_max_chars = args.get("max_chars")
    max_chars = int(raw_max_chars) if isinstance(raw_max_chars, (int, float, str)) and raw_max_chars else 30_000
    shown = truncate(full, max_chars) + cut_off_note
    return ToolOutput(shown, r.status_code >= 400, untruncated=full + cut_off_note)


def web_tools() -> list[Tool]:
    return [Tool("WebFetch", "Fetch a URL and return its content as plain text (HTML is converted).",
                 obj({"url": {"type": "string"},
                      "max_chars": {"type": "integer", "description": "Truncate to this many chars (default 30000)."}},
                     ["url"]),
                 _web_fetch, kind="web", read_only=True)]
