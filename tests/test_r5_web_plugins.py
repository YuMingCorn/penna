"""Targeted tests for Round 5 Slice E (web_search, schema, and plugin helpers)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from penna.context.plugins.discovery import approved_plugin_mcp, discover_plugins
from penna.context.plugins.loader import load_plugin_pack
from penna.context.plugins.models import (
    PluginDiscoveryResult,
    PluginPack,
    replace_pack_tree,
    resolve_contained,
)
from penna.tools.schema import validate_args
from penna.tools.web_search import (
    SearchConfig,
    SearchQuery,
    SearchResult,
    parse_search_query,
    register_search_provider,
    run_search,
)


def test_validate_args_deduplicates_repeated_required_keys() -> None:
    schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "path", "content", "path"],
    }
    _out, errors = validate_args(schema, {})
    assert errors == ["missing required argument(s): path (string), content (string)"]


def test_approved_plugin_mcp_first_wins_on_normalized_collision(tmp_path: Path) -> None:
    high = PluginPack(
        prefix="foo.bar",
        root=tmp_path / "high",
        source="penna_plugins",
        enabled=True,
        mcp_approved=True,
        mcp_servers={"srv": {"command": "high-cmd"}},
    )
    low = PluginPack(
        prefix="foo_bar",
        root=tmp_path / "low",
        source="plugin_paths",
        enabled=True,
        mcp_approved=True,
        mcp_servers={"srv": {"command": "low-cmd"}, "extra": {"command": "extra-cmd"}},
    )
    same_pack_collision = PluginPack(
        prefix="alpha",
        root=tmp_path / "alpha",
        source="penna_plugins",
        enabled=True,
        mcp_approved=True,
        mcp_servers={
            "my.srv": {"command": "first-cmd"},
            "my_srv": {"command": "second-cmd"},
        },
    )

    result = approved_plugin_mcp(PluginDiscoveryResult(packs=(high, low, same_pack_collision)))
    assert result == {
        "plugin_foo_bar_srv": {"command": "high-cmd"},
        "plugin_foo_bar_extra": {"command": "extra-cmd"},
        "plugin_alpha_my_srv": {"command": "first-cmd"},
    }


def test_resolve_contained_with_pre_resolved_root(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    inside = root / "skills" / "demo" / "SKILL.md"
    inside.parent.mkdir(parents=True)
    inside.write_text("ok", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("no", encoding="utf-8")

    resolved_root = root.resolve(strict=True)
    assert resolve_contained(root, inside, resolved_root=resolved_root) == inside.resolve(strict=True)
    assert resolve_contained(root, outside, resolved_root=resolved_root) is None
    assert resolve_contained(root, root / "missing.txt", resolved_root=resolved_root) is None


def test_replace_pack_tree_rolls_back_on_swap_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "installed_pack"
    target.mkdir()
    (target / "marker.txt").write_text("old-version", encoding="utf-8")

    src = tmp_path / "new_pack"
    src.mkdir()
    (src / "marker.txt").write_text("new-version", encoding="utf-8")

    real_rename = Path.rename

    def fail_staging_rename(self: Path, new_target: str | Path) -> Path:
        if self.name == f".{target.name}.installing":
            raise KeyboardInterrupt("simulated interrupt mid-swap")
        return real_rename(self, new_target)

    monkeypatch.setattr(Path, "rename", fail_staging_rename)

    with pytest.raises(KeyboardInterrupt, match="simulated interrupt mid-swap"):
        replace_pack_tree(src, target)

    assert target.is_dir()
    assert (target / "marker.txt").read_text(encoding="utf-8") == "old-version"
    assert not target.with_name(f".{target.name}.installing").exists()
    assert not target.with_name(f".{target.name}.old").exists()


def test_replace_pack_tree_replaces_existing_and_new_targets(tmp_path: Path) -> None:
    src_v1 = tmp_path / "v1"
    src_v1.mkdir()
    (src_v1 / "version.txt").write_text("1", encoding="utf-8")

    src_v2 = tmp_path / "v2"
    src_v2.mkdir()
    (src_v2 / "version.txt").write_text("2", encoding="utf-8")

    target = tmp_path / "pack"
    replace_pack_tree(src_v1, target)
    assert (target / "version.txt").read_text(encoding="utf-8") == "1"

    replace_pack_tree(src_v2, target)
    assert (target / "version.txt").read_text(encoding="utf-8") == "2"
    assert not target.with_name(f".{target.name}.installing").exists()
    assert not target.with_name(f".{target.name}.old").exists()


def test_parse_search_query_shares_tuple_and_skips_redundant_dedup() -> None:
    q = parse_search_query(
        {
            "query": "python typing",
            "domains": ["docs.python.org", "python.org"],
            "allowed_domains": ["python.org", "peps.python.org"],
        }
    )
    assert q.allowed_domains == ("docs.python.org", "python.org", "peps.python.org")
    assert q.domains is q.allowed_domains
    assert q.effective_allowed_domains is q.allowed_domains

    mixed = SearchQuery(query="q", domains=("a.org", "b.org"), allowed_domains=("b.org", "c.org"))
    assert mixed.effective_allowed_domains == ("a.org", "b.org", "c.org")


def test_run_search_validates_endpoint_url_once() -> None:
    calls = 0

    class CountingProvider:
        name = "r5_counting_provider"
        default_base_url = "https://counting.example/search"
        requires_api_key = False
        requires_base_url = False

        def endpoint_url(self, config: SearchConfig) -> str:
            nonlocal calls
            calls += 1
            return config.base_url or self.default_base_url

        def build_request(
            self, query: SearchQuery, config: SearchConfig
        ) -> tuple[str, str, dict[str, str], dict[str, str | int] | None, dict[str, object] | None]:
            return ("GET", self.endpoint_url(config), {}, {"q": query.query}, None)

        def parse_response(self, payload: object, max_results: int) -> list[SearchResult]:
            return [SearchResult("Result", "https://counting.example/1")][:max_results]

    register_search_provider(CountingProvider())
    results = asyncio.run(
        run_search(
            SearchQuery(query="hello"),
            SearchConfig(provider="r5_counting_provider"),
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
        )
    )
    assert len(results) == 1
    assert calls == 1


def test_load_and_discover_project_plugin_with_pre_resolved_roots(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    pack_dir = work / ".penna" / "plugins" / "demo"
    (pack_dir / "skills" / "hello").mkdir(parents=True)
    (pack_dir / "plugin.json").write_text('{"name": "demo", "version": "1.0.0"}', encoding="utf-8")
    (pack_dir / "skills" / "hello" / "SKILL.md").write_text(
        "---\nname: hello\ndescription: Say hi\n---\nBody\n",
        encoding="utf-8",
    )
    (pack_dir / ".mcp.json").write_text('{"mcpServers": {"srv": {"command": "echo"}}}', encoding="utf-8")

    pack, notices = load_plugin_pack(pack_dir, source="project_plugins", scope="project")
    assert pack is not None
    assert not any(n.severity == "error" for n in notices)
    assert pack.skills[0].pack_root == pack_dir.resolve(strict=True)

    discovered = discover_plugins(
        home=home,
        workdir=work,
        trusted=True,
        approved_plugin_exec=[f"project:{work.resolve(strict=True)}:demo"],
    )
    assert [p.prefix for p in discovered.packs] == ["demo"]
    assert discovered.packs[0].mcp_approved is True
