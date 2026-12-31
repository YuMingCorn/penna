"""Headless browser session, Playwright backend, and Browser tool."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import itertools
import warnings
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Protocol


def playwright_available() -> bool:
    """Return True when the optional `playwright` package is importable (ADR 0001)."""
    return importlib.util.find_spec("playwright") is not None

from penna.config.defaults import int_constant
from penna.config.primitives import env_raw
from penna.tools.base import Tool, ToolContext, ToolOutput, obj, truncate
from penna.tools.web import url_host
from penna.utils.path_safety import resolve_path

READ_ONLY_ACTIONS = {"read", "close"}
ELEMENT_LIMIT = 60
ACTION_TIMEOUT_MS = 10_000

INSTALL_HINT = ("Browser 工具需要 Playwright：pip install playwright && python -m playwright install chromium"
                "（或設定 PENNA_BROWSER_PATH 指向已安裝的 Chromium / Chrome）")

_ELEMENTS_JS = """
(limit) => {
  const out = [];
  const sel = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const name = el.getAttribute('name');
    if (name) return el.tagName.toLowerCase() + '[name="' + name + '"]';
    const label = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim();
    if (label && label.length <= 40) return 'text=' + label.replace(/\\s+/g, ' ');
    return null;
  };
  for (const el of document.querySelectorAll('a[href], button, input, textarea, select, [role=button], [onclick]')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const s = sel(el);
    if (!s) continue;
    const kind = el.tagName.toLowerCase() + (el.type ? '[' + el.type + ']' : '');
    const text = (el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 60);
    out.push(kind + '  ' + s + (text && !s.includes(text) ? '  "' + text + '"' : ''));
    if (out.length >= limit) break;
  }
  return out;
}
"""


class _PlaywrightLocator(Protocol):
    @property
    def first(self) -> _PlaywrightLocator: ...
    async def inner_text(self) -> str: ...
    async def click(self) -> None: ...
    async def fill(self, value: str) -> None: ...
    async def press(self, key: str) -> None: ...


class _PlaywrightPage(Protocol):
    url: str

    def set_default_timeout(self, timeout: float) -> None: ...
    async def goto(self, url: str, *, wait_until: str, timeout: int) -> object: ...
    async def title(self) -> str: ...
    def locator(self, selector: str) -> _PlaywrightLocator: ...
    async def inner_text(self, selector: str) -> str: ...
    async def evaluate(self, expression: str, arg: object = None) -> list[str]: ...
    async def wait_for_load_state(self, state: str, *, timeout: int) -> None: ...
    async def screenshot(self, *, path: str, full_page: bool) -> object: ...


class _PlaywrightBrowser(Protocol):
    async def new_page(self) -> _PlaywrightPage: ...
    async def close(self) -> None: ...


class _PlaywrightChromium(Protocol):
    async def launch(self, *, headless: bool = ..., executable_path: str | None = ...) -> _PlaywrightBrowser: ...


class _PlaywrightInstance(Protocol):
    chromium: _PlaywrightChromium

    async def stop(self) -> None: ...


class BrowserBackend(Protocol):
    url: str

    async def navigate(self, url: str) -> str: ...
    async def read(self, selector: str | None) -> tuple[str, str, list[str]]: ...
    async def click(self, selector: str) -> None: ...
    async def type(self, selector: str, text: str, submit: bool) -> None: ...
    async def screenshot(self, path: Path) -> None: ...
    async def close(self) -> None: ...


async def _close_quietly(*closers: Callable[[], Awaitable[None]]) -> None:
    if not closers:
        return
    first, *rest = closers
    try:
        await first()
    except Exception as exc:
        warnings.warn(f"瀏覽器收尾時出錯，已略過：{exc!r}", RuntimeWarning, stacklevel=2)
    finally:
        await _close_quietly(*rest)


class PlaywrightBackend:
    def __init__(self, headless: bool = True, executable_path: str | None = None):
        self.headless = headless
        self.executable_path = executable_path or env_raw("PENNA_BROWSER_PATH") or None
        self._pw: _PlaywrightInstance | None = None
        self._browser: _PlaywrightBrowser | None = None
        self._page: _PlaywrightPage | None = None
        self._launching = asyncio.Lock()
        self.url = ""

    async def _ensure(self) -> _PlaywrightPage:
        async with self._launching:
            if self._page is not None:
                return self._page
            try:
                pw_api = importlib.import_module("playwright.async_api")
            except ImportError as e:
                raise RuntimeError(INSTALL_HINT) from e
            pw: _PlaywrightInstance = await pw_api.async_playwright().start()
            browser: _PlaywrightBrowser | None = None
            try:
                if self.executable_path:
                    browser = await pw.chromium.launch(headless=self.headless, executable_path=self.executable_path)
                else:
                    browser = await pw.chromium.launch(headless=self.headless)
                page = await browser.new_page()
                page.set_default_timeout(ACTION_TIMEOUT_MS)
            except BaseException as e:
                await _close_quietly(*([browser.close] if browser is not None else []), pw.stop)
                if browser is None and isinstance(e, Exception):
                    raise RuntimeError(f"{INSTALL_HINT}\n啟動失敗：{e}") from e
                raise
            self._pw, self._browser, self._page = pw, browser, page
            return page

    async def navigate(self, url: str) -> str:
        page = await self._ensure()
        await page.goto(url, wait_until="domcontentloaded", timeout=int_constant("BROWSER_NAV_TIMEOUT_MS"))
        self.url = page.url
        return str(await page.title())

    async def read(self, selector: str | None) -> tuple[str, str, list[str]]:
        page = await self._ensure()
        text = await page.locator(selector).first.inner_text() if selector else await page.inner_text("body")
        elements = [] if selector else await page.evaluate(_ELEMENTS_JS, ELEMENT_LIMIT)
        self.url = page.url
        return await page.title(), text, elements

    @staticmethod
    async def _wait_load(page: _PlaywrightPage) -> None:
        try:
            pw_api = importlib.import_module("playwright.async_api")
            timeout_errors: tuple[type[BaseException], ...] = (pw_api.TimeoutError, TimeoutError)
        except ImportError:
            timeout_errors = (TimeoutError,)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5_000)
        except timeout_errors:
            pass

    async def click(self, selector: str) -> None:
        page = await self._ensure()
        await page.locator(selector).first.click()
        await self._wait_load(page)
        self.url = page.url

    async def type(self, selector: str, text: str, submit: bool) -> None:
        page = await self._ensure()
        loc = page.locator(selector).first
        await loc.fill(text)
        if submit:
            await loc.press("Enter")
            await self._wait_load(page)
        self.url = page.url

    async def screenshot(self, path: Path) -> None:
        page = await self._ensure()
        await page.screenshot(path=str(path), full_page=True)

    async def close(self) -> None:
        try:
            async with asyncio.timeout(1.5):
                async with self._launching:
                    browser, pw = self._browser, self._pw
                    self._pw = self._browser = self._page = None
                    self.url = ""
                    await _close_quietly(*([browser.close] if browser is not None else []),
                                         *([pw.stop] if pw is not None else []))
        except TimeoutError:
            self._pw = self._browser = self._page = None
            self.url = ""


class BrowserSession:
    def __init__(self, backend: BrowserBackend | None = None):
        self.backend = backend or PlaywrightBackend()
        self._shots = itertools.count(1)

    @property
    def url(self) -> str:
        return getattr(self.backend, "url", "") or ""

    def target_host(self, args: Mapping[str, object]) -> str:
        if args.get("action") == "navigate":
            return url_host(args)
        return url_host({"url": self.url})

    async def close(self) -> None:
        await self.backend.close()


def browser_tool(session: BrowserSession) -> Tool:
    async def run(args: dict[str, object], tctx: ToolContext) -> ToolOutput:
        action = args.get("action")
        b = session.backend
        try:
            if action == "navigate":
                url = str(args.get("url") or "")
                if not url.startswith(("http://", "https://", "file://")):
                    return ToolOutput("Error: url must start with http://, https:// or file://", True)
                title = await b.navigate(url)
                return ToolOutput(f"Opened {b.url}\nTitle: {title}\nUse action=read to see the page.")
            if action == "read":
                if not b.url:
                    return ToolOutput("Error: no page is open; use action=navigate first", True)
                raw_sel = args.get("selector")
                title, text, elements = await b.read(str(raw_sel) if raw_sel else None)
                head = [f"URL: {b.url}", f"Title: {title}", ""]
                tail = ["", "Interactive elements (kind  selector  text):", *elements] if elements else []
                shown = "\n".join([*head, truncate(text.strip(), int_constant("BROWSER_TEXT_LIMIT")), *tail])
                return ToolOutput(shown, untruncated="\n".join([*head, text.strip(), *tail]))
            if action in ("click", "type"):
                sel = str(args.get("selector") or "")
                if not sel:
                    return ToolOutput("Error: selector is required", True)
                if not b.url:
                    return ToolOutput("Error: no page is open; use action=navigate first", True)
                if action == "click":
                    await b.click(sel)
                    return ToolOutput(f"Clicked {sel}. Now at {b.url}")
                await b.type(sel, str(args.get("text") or ""), bool(args.get("submit")))
                return ToolOutput(f"Typed into {sel}{' and pressed Enter' if args.get('submit') else ''}. Now at {b.url}")
            if action == "screenshot":
                if not b.url:
                    return ToolOutput("Error: no page is open; use action=navigate first", True)
                raw = args.get("path") or f".penna/screenshots/{next(session._shots)}.png"
                path = resolve_path(tctx.workdir, str(raw))
                path.parent.mkdir(parents=True, exist_ok=True)
                await b.screenshot(path)
                return ToolOutput(f"Saved screenshot of {b.url} to {path}")
            if action == "close":
                await b.close()
                return ToolOutput("Browser closed")
            return ToolOutput("Error: action must be navigate, read, click, type, screenshot or close", True)
        except RuntimeError as e:
            return ToolOutput(f"Error: {e}", True)
        except Exception as e:  # noqa: BLE001 - isolate Playwright and backend errors into ToolOutput
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            return ToolOutput(f"Error: {action} failed: {msg}", True)

    def target_path(args: dict[str, object], workdir: Path) -> Path | None:
        if args.get("action") != "screenshot":
            return None
        raw = args.get("path") or ".penna/screenshots/screenshot.png"
        return resolve_path(workdir, str(raw))

    tool = Tool(
        "Browser",
        "Control a headless browser tab (runs JavaScript, keeps state between calls). Actions: navigate(url), "
        "read(selector?) returns page text plus interactive elements with selectors, click(selector), "
        "type(selector, text, submit?), screenshot(path?), close. Use WebFetch instead for simple static pages. "
        "Selectors are Playwright selectors: CSS (#id, input[name=q]) or text=Label.",
        obj({"action": {"type": "string", "enum": ["navigate", "read", "click", "type", "screenshot", "close"]},
             "url": {"type": "string"}, "selector": {"type": "string"}, "text": {"type": "string"},
             "submit": {"type": "boolean"}, "path": {"type": "string"}},
            ["action"]),
        run, kind="browser", read_only=False,
        read_only_fn=lambda a: a.get("action") in READ_ONLY_ACTIONS,
        target_host=session.target_host,
        target_path_fn=target_path)
    return tool
