from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, given, settings, strategies as st
from rich.console import Console

from penna.cli import admin

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


rule_bodies = st.text(alphabet=st.sampled_from(list("ab[]/*-_ .")), min_size=1, max_size=12).filter(str.strip)
rule_lists = st.lists(rule_bodies.map(lambda body: f"Read({body.strip()})"), min_size=1, max_size=3, unique=True)


@props(35)
@given(deny=rule_lists, ask=rule_lists)
def test_admin_check_prints_every_rule_exactly_as_written_even_when_it_looks_like_markup(deny, ask):
    with tempfile.TemporaryDirectory() as folder, mock.patch.object(admin, "_elevated", lambda: False):
        path = Path(folder) / "managed-settings.json"
        path.write_text(json.dumps({"permissions": {"deny": deny, "ask": ask}}), encoding="utf-8")
        out = io.StringIO()
        admin.check(path, Console(file=out, width=400, highlight=False))
    shown = out.getvalue()
    assert "、".join(deny) in shown
    assert "、".join(ask) in shown


nested_folders = st.lists(st.sampled_from(["a", "b", "c d", "中文"]), max_size=3)


@props(40)
@given(nested=nested_folders)
def test_writable_dir_probe_climbs_to_an_existing_parent_and_leaves_nothing_behind(nested):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        before = sorted(p.name for p in root.rglob("*"))
        target = root.joinpath(*nested, "audit.jsonl")
        assert admin._writable_dir(target) is True
        assert sorted(p.name for p in root.rglob("*")) == before


@props(40)
@given(error=st.sampled_from([PermissionError("denied"), FileNotFoundError("gone"), OSError(5, "io"), OSError("x")]))
def test_writable_dir_probe_reports_false_for_any_os_error_instead_of_raising(error):
    with tempfile.TemporaryDirectory() as folder, mock.patch.object(admin, "sibling_temp", side_effect=error):
        assert admin._writable_dir(Path(folder) / "audit.jsonl") is False


@props(60)
@given(content=st.binary(max_size=64))
def test_write_check_opens_the_file_for_writing_without_changing_it(content):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "managed-settings.json"
        path.write_bytes(content)
        assert admin._can_write_file(path) is True
        assert path.read_bytes() == content
        assert admin._can_write_file(Path(folder) / "missing.json") is False
