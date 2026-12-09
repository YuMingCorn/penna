"""Helpers moved out of tests/test_browser.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from pathlib import Path


class FakeBackend:
    def __init__(self):
        self.url, self.log, self.closed = "", [], False

    async def navigate(self, url):
        self.url = url
        self.log.append(("navigate", url))
        return "Fake"

    async def read(self, selector):
        self.log.append(("read", selector))
        return "Fake", "Hello 頁面", ["button  #go  \"Go\""]

    async def click(self, selector):
        self.log.append(("click", selector))
        if selector == "#missing":
            raise TimeoutError("Timeout 10000ms exceeded waiting for locator('#missing')")

    async def type(self, selector, text, submit):
        self.log.append(("type", selector, text, submit))

    async def screenshot(self, path):
        Path(path).write_bytes(b"\x89PNG")

    async def close(self):
        self.closed = True
        self.url = ""
