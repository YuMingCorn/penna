"""Shared set-up for tests that call app.build and compare what it prints."""

from __future__ import annotations

from penna.config.primitives import user_config_dir
from penna.context.user_file import sync_user_file


def settle_user_file() -> None:
    """The state after a first start: the complete User file already exists in PENNA_HOME, so a build prints no
    "file created" line. Call it after PENNA_HOME is set."""
    report = sync_user_file(user_config_dir())
    assert not report.errors, report.errors
