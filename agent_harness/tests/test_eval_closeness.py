"""Offline validation tests for PR-08: 14-task local-model parity benchmark definitions."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_eval_module():
    import sys
    path = Path(__file__).resolve().parents[2] / "scripts" / "eval_closeness.py"
    spec = importlib.util.spec_from_file_location("eval_closeness", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_eval_closeness_has_14_unique_tasks(tmp_path: Path):
    mod = _load_eval_module()
    tasks = mod.TASKS
    assert len(tasks) == 14
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids))
    assert sum(1 for t in tasks if t.suite == "coding") == 3
    assert sum(1 for t in tasks if t.suite == "harness") == 11

    # Every task prepares cleanly into a temp directory and its check_fn is callable.
    # The coding checks each run pytest in a subprocess, so run the checks concurrently.
    from concurrent.futures import ThreadPoolExecutor

    dirs = [mod._prepare_dir(task, tmp_path, "giga") for task in tasks]
    assert all(wd.is_dir() for wd in dirs)
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(lambda pair: pair[0].check_fn(pair[1], [""]), zip(tasks, dirs)))
    for ok, detail in results:
        assert isinstance(ok, bool)
        assert isinstance(detail, str)
