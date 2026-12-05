from __future__ import annotations

import asyncio
import sys
from types import ModuleType

import pytest

from penna.tools.browser import PlaywrightBackend


class _Page:
    url = "https://example.com"

    def set_default_timeout(self, ms: int) -> None:
        pass

    async def goto(self, url: str, **kw) -> None:
        pass

    async def title(self) -> str:
        return "title"


class _GatedLauncher:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.stopped: list[str] = []

    def install(self, monkeypatch) -> None:
        launcher = self

        class _Browser:
            async def new_page(self):
                return _Page()

            async def close(self) -> None:
                launcher.stopped.append("browser")

        class _Chromium:
            async def launch(self, **kw):
                launcher.entered.set()
                await launcher.release.wait()
                return _Browser()

        class _Playwright:
            chromium = _Chromium()

            async def stop(self) -> None:
                launcher.stopped.append("playwright")

        class _Starter:
            async def start(self):
                return _Playwright()

        playwright_module, async_module = ModuleType("playwright"), ModuleType("playwright.async_api")
        async_module.async_playwright = lambda: _Starter()
        monkeypatch.setitem(sys.modules, "playwright", playwright_module)
        monkeypatch.setitem(sys.modules, "playwright.async_api", async_module)


@pytest.mark.asyncio
async def test_closing_while_the_browser_is_launching_stops_the_browser_that_finishes_launching(monkeypatch):
    launcher = _GatedLauncher()
    launcher.install(monkeypatch)
    backend = PlaywrightBackend()
    navigating = asyncio.create_task(backend.navigate("https://example.com"))
    await asyncio.wait_for(launcher.entered.wait(), 5)
    closing = asyncio.create_task(backend.close())
    await asyncio.sleep(0.05)
    launcher.release.set()
    await asyncio.wait_for(asyncio.gather(navigating, closing, return_exceptions=True), 5)
    assert sorted(launcher.stopped) == ["browser", "playwright"]
    assert backend._page is None and backend._browser is None


@pytest.mark.asyncio
async def test_a_second_browser_can_launch_after_a_close_that_waited_for_the_first(monkeypatch):
    launcher = _GatedLauncher()
    launcher.release.set()
    launcher.install(monkeypatch)
    backend = PlaywrightBackend()
    await backend.navigate("https://example.com")
    await backend.close()
    await backend.navigate("https://example.com")
    await backend.close()
    assert launcher.stopped == ["browser", "playwright"] * 2


@pytest.mark.asyncio
async def test_a_failing_browser_close_is_reported_and_playwright_still_stops(monkeypatch):
    launcher = _GatedLauncher()
    launcher.release.set()
    launcher.install(monkeypatch)
    backend = PlaywrightBackend()
    await backend.navigate("https://example.com")

    async def broken_close() -> None:
        raise ConnectionResetError("browser already gone")

    backend._browser.close = broken_close
    with pytest.warns(RuntimeWarning, match="browser already gone"):
        await backend.close()
    assert launcher.stopped == ["playwright"]


@pytest.mark.asyncio
async def test_cancelling_the_close_while_the_browser_stops_still_stops_playwright(monkeypatch):
    launcher = _GatedLauncher()
    launcher.release.set()
    launcher.install(monkeypatch)
    backend = PlaywrightBackend()
    await backend.navigate("https://example.com")
    browser_closing = asyncio.Event()

    async def hanging_close() -> None:
        browser_closing.set()
        await asyncio.sleep(60)

    backend._browser.close = hanging_close
    closing = asyncio.create_task(backend.close())
    await asyncio.wait_for(browser_closing.wait(), 5)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert launcher.stopped == ["playwright"]
