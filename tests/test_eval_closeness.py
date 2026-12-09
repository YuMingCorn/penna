"""Offline validation tests for PR-08: 14-task local-model parity benchmark definitions."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


def _load_eval_module():
    import sys
    path = Path(__file__).resolve().parents[1] / "scripts" / "eval_closeness.py"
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

    dirs = [mod._prepare_dir(task, tmp_path, "penna") for task in tasks]
    assert all(wd.is_dir() for wd in dirs)
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(lambda pair: pair[0].check_fn(pair[1], [""]), zip(tasks, dirs)))
    for ok, detail in results:
        assert isinstance(ok, bool)
        assert isinstance(detail, str)


def test_api_key_reaches_penna_through_env_not_argv(tmp_path: Path, monkeypatch):
    import subprocess

    mod = _load_eval_module()
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    task = mod.TASKS[0]
    wd = mod._prepare_dir(task, tmp_path, "penna")
    mod.run_one("penna", task, wd, timeout=5, claude_bin=Path("claude"), base_url="http://h/v1",
                api_key="sk-SECRET", model="m", temperature=1.0)
    cmd, env = seen[0]
    assert "sk-SECRET" not in " ".join(cmd) and "--api-key" not in cmd
    assert env["OPENAI_API_KEY"] == "sk-SECRET" and env["AGENT_TEMPERATURE"] == "1.0"


def test_count_secret_scans_report_and_trace_folder(tmp_path: Path):
    mod = _load_eval_module()
    (tmp_path / "report.json").write_text("sk-SECRET", encoding="utf-8")
    (tmp_path / "traces" / "t1").mkdir(parents=True)
    (tmp_path / "traces" / "t1" / "s.jsonl").write_text("x sk-SECRET y sk-SECRET", encoding="utf-8")
    assert mod.count_secret("sk-SECRET", tmp_path / "report.json", tmp_path / "traces") == 3
    assert mod.count_secret(None, tmp_path) == 0


# ---------------------------------------------------------------------------
# --split、stream-json 驅動 penna、token 用量
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 報告只增不改、sha / 模型 / trace 路徑、--enforce、門檻單一來源、CHEAT 移除、compaction_recall
# ---------------------------------------------------------------------------


# ---- compaction_recall -----------------------------------------------------------------------------------------


