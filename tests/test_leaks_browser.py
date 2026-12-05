from __future__ import annotations

import asyncio
import sys
import types

import pytest

from penna.tools.browser import PlaywrightBackend


class FakePage:
    url = "https://example.test/"

    def set_default_timeout(self, ms: int) -> None:
        pass

    async def goto(self, url: str, **kwargs) -> None:
        pass

    async def title(self) -> str:
        return "title"


class FakeBrowser:
    def __init__(self, world: "FakePlaywrightWorld", fail_new_page: bool, fail_close: bool) -> None:
        self.world = world
        self.fail_new_page = fail_new_page
        self.fail_close = fail_close
        self.closed = False

    async def new_page(self) -> FakePage:
        if self.fail_new_page:
            raise RuntimeError("target crashed")
        return FakePage()

    async def close(self) -> None:
        self.closed = True
        if self.fail_close:
            raise RuntimeError("browser already dead")


class FakeDriver:
    def __init__(self, world: "FakePlaywrightWorld") -> None:
        self.world = world
        self.stopped = False
        self.chromium = types.SimpleNamespace(launch=self.launch)

    async def launch(self, **kwargs) -> FakeBrowser:
        await self.world.launch_gate.wait()
        if self.world.fail_launch:
            raise RuntimeError("no chromium")
        browser = FakeBrowser(self.world, self.world.fail_new_page, self.world.fail_close)
        self.world.browsers.append(browser)
        return browser

    async def stop(self) -> None:
        self.stopped = True


class FakePlaywrightWorld:
    def __init__(self) -> None:
        self.drivers: list[FakeDriver] = []
        self.browsers: list[FakeBrowser] = []
        self.fail_launch = False
        self.fail_new_page = False
        self.fail_close = False
        self.launch_gate = asyncio.Event()
        self.launch_gate.set()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self

        class Starter:
            async def start(self) -> FakeDriver:
                await asyncio.sleep(0)
                driver = FakeDriver(world)
                world.drivers.append(driver)
                return driver

        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: Starter()
        api.TimeoutError = TimeoutError
        package = types.ModuleType("playwright")
        package.async_api = api
        monkeypatch.setitem(sys.modules, "playwright", package)
        monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    def leaked(self) -> tuple[list[FakeDriver], list[FakeBrowser]]:
        return ([d for d in self.drivers if not d.stopped], [b for b in self.browsers if not b.closed])


@pytest.fixture
def world(monkeypatch) -> FakePlaywrightWorld:
    world = FakePlaywrightWorld()
    world.install(monkeypatch)
    return world


@pytest.mark.asyncio
async def test_failure_opening_the_first_page_closes_the_browser_and_driver(world):
    world.fail_new_page = True
    backend = PlaywrightBackend()
    with pytest.raises(RuntimeError, match="target crashed"):
        await backend.navigate("https://example.test/")
    assert world.leaked() == ([], [])
    world.fail_new_page = False
    await backend.navigate("https://example.test/")
    await backend.close()
    assert world.leaked() == ([], [])
    assert len(world.drivers) == 2


@pytest.mark.asyncio
async def test_failed_browser_launch_stops_the_driver_and_reports_how_to_install(world):
    world.fail_launch = True
    backend = PlaywrightBackend()
    with pytest.raises(RuntimeError, match="no chromium"):
        await backend.navigate("https://example.test/")
    assert world.leaked() == ([], [])


@pytest.mark.asyncio
async def test_cancelling_the_browser_launch_stops_the_driver(world):
    world.launch_gate.clear()
    backend = PlaywrightBackend()
    navigating = asyncio.create_task(backend.navigate("https://example.test/"))
    while not world.drivers:
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    navigating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await navigating
    assert world.leaked() == ([], [])


@pytest.mark.asyncio
async def test_closing_stops_the_driver_even_when_the_browser_is_already_dead(world):
    world.fail_close = True
    backend = PlaywrightBackend()
    await backend.navigate("https://example.test/")
    with pytest.warns(RuntimeWarning, match="browser already dead"):
        await backend.close()
    assert world.leaked()[0] == []
    assert backend.url == ""
    await backend.close()


@pytest.mark.asyncio
async def test_concurrent_first_use_starts_one_browser(world):
    backend = PlaywrightBackend()
    await asyncio.gather(*(backend.navigate("https://example.test/") for _ in range(4)))
    assert len(world.drivers) == 1 and len(world.browsers) == 1
    await backend.close()
    assert world.leaked() == ([], [])
