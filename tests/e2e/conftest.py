"""Every test under tests/e2e is an end-to-end test: mark it `e2e` so `-m e2e` and `-m "not e2e"` select them."""

from __future__ import annotations

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/e2e/" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.e2e)
