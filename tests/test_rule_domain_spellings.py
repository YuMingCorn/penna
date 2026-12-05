from __future__ import annotations

import pytest

from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools

WEB_FETCH = default_tools().get("WebFetch")


def verdict(tmp_path, url: str, mode: str = "bypassPermissions", deny=(), allow=()) -> str:
    engine = PermissionEngine.from_strings(allow=allow, deny=deny)
    return engine.check(CheckScope(mode, tmp_path), WEB_FETCH, {"url": url}).verdict


@pytest.mark.parametrize("url", [
    "http://evil.com/x",
    "http://EVIL.com/x",
    "http://evil.com./x",
    "http://evil。com/x",
    "http://evil.com:8443/x",
    "http://sub.evil.com./x",
    "http://user@evil.com/x",
])
def test_a_denied_domain_covers_every_spelling_of_its_host(tmp_path, url):
    assert verdict(tmp_path, url, deny=["WebFetch(domain:evil.com)"]) == "deny"


@pytest.mark.parametrize("url", ["http://notevil.com/", "http://evil.com.good.com/", "http://good.com/?u=evil.com"])
def test_a_denied_domain_does_not_cover_other_hosts(tmp_path, url):
    assert verdict(tmp_path, url, deny=["WebFetch(domain:evil.com)"]) == "allow"


@pytest.mark.parametrize("url", ["https://good.com/x", "https://good.com./x", "https://docs.good.com./x", "https://good。com/x"])
def test_an_allowed_domain_covers_the_same_spellings(tmp_path, url):
    assert verdict(tmp_path, url, mode="default", allow=["WebFetch(domain:good.com)"]) == "allow"


def test_a_host_that_cannot_be_normalized_is_still_matched_as_written(tmp_path):
    assert verdict(tmp_path, "http://a..evil.com/", deny=["WebFetch(domain:a..evil.com)"]) == "deny"
