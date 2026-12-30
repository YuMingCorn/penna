"""Wave 1B verification: classifier removal, legacy settings compatibility, memory role, and shared-KV guards."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from penna.context.memory.extract import (
    MemoryExtractor,
    consolidate_project_store,
    resolve_extraction_route,
)
from penna.context.memory.store import PENDING_EXTRACT_WAL_NAME, FileMemoryStore
from penna.context.settings import load_settings
from penna.model.dialect import EngineDialect, EngineProbe
from penna.model.dispatch import WORKLOAD_ROLES
from penna.model.endpoint import Endpoint
from penna.model.node_config import VALID_ROLES, ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.core.loop import TurnRunner
from penna.runtime.core.loop_guard import LoopGuardConfig
from penna.tools import default_tools
from penna.utils import events as ev

from .agent_factory import make_agent


class _ScriptedModel:
    """Minimal stand-in model tracking calls and optional dialect KV isolation."""

    def __init__(
        self,
        name: str,
        base_url: str,
        reply: str,
        *,
        kv_isolated_slots: bool = False,
        max_concurrency: int = 2,
    ) -> None:
        self.name = name
        self.model = name
        self.base_url = base_url
        self.reply = reply
        self.calls: int = 0
        self.endpoint = Endpoint()
        self.endpoint.semaphore._limit = max_concurrency
        self.endpoint.subagent_semaphore._limit = max_concurrency
        self.endpoint.background_subagent_semaphore._limit = max(1, max_concurrency - 1)
        self.endpoint.reported_slots = max_concurrency
        self.endpoint.detected_dialect = "ollama" if not kv_isolated_slots else "vllm"
        self.concurrency_setting: int | None = max_concurrency
        self.global_concurrency: int | None = None
        self.connect_retry_budget_s: float | None = 0.0
        self.dialect = EngineDialect(
            name="ollama" if not kv_isolated_slots else "vllm",
            default_concurrency=max_concurrency,
            context_sources=("models",),
            kv_isolated_slots=kv_isolated_slots,
        )
        self.last_probe = EngineProbe(healthy=True, latency_ms=10.0)

    def derived_concurrency(self) -> int:
        return self.concurrency_setting or 2

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        **kwargs: object,
    ) -> AsyncIterator[ev.Event]:
        del messages, tools, kwargs
        self.calls += 1
        yield ev.TextDelta(text=self.reply)
        yield ev.StreamDone(finish_reason="stop")


def _make_memory_store(tmp_path: Path) -> FileMemoryStore:
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=mem_dir, scope="project", source="default")


def test_auto_mode_zero_llm_and_dont_ask_denies_ask(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    tools = default_tools()
    engine = PermissionEngine()
    assert not hasattr(engine, "classifier")

    # Safe workspace edit is allowed deterministically in auto mode.
    d_edit = asyncio.run(
        engine.decide_async(
            CheckScope("auto", repo),
            tools.get("Write"),
            {"file_path": "hello.py", "content": "print(1)\n"},
        )
    )
    assert d_edit.verdict == "allow"
    assert d_edit.source == "mode"

    # Non-allowlisted ops return ask in auto mode (zero LLM calls).
    d_outside = asyncio.run(
        engine.decide_async(
            CheckScope("auto", repo),
            tools.get("Write"),
            {"file_path": str(outside), "content": "x"},
        )
    )
    assert d_outside.verdict == "ask"
    assert d_outside.source == "auto"

    d_bash = asyncio.run(
        engine.decide_async(
            CheckScope("auto", repo),
            tools.get("Bash"),
            {"command": "python -c 'print(1)'"},
        )
    )
    assert d_bash.verdict == "ask"

    # dontAsk converts ask to deny via check_async.
    d_dont = asyncio.run(
        engine.check_async(
            CheckScope("dontAsk", repo),
            tools.get("Write"),
            {"file_path": str(outside), "content": "x"},
        )
    )
    assert d_dont.verdict == "deny"


def test_legacy_classifier_settings_load_with_warning_and_no_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_dir = tmp_path / "home" / ".penna"
    cfg_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (cfg_dir / "settings.json").write_text(
        json.dumps({
            "config": {
                "classifier_model": "old-clf",
                "classifier_two_stage": True,
                "classifier_timeout": 15.0,
            },
            "models": {
                "nodes": {
                    "lead-n": {
                        "provider": "openai",
                        "base_url": "http://127.0.0.1:18080/v1",
                        "model": "qwen",
                    }
                },
                "routing": {"lead": "lead-n", "classifier": "lead-n"},
            },
        }),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        settings = load_settings(repo, home=tmp_path / "home")

    assert "classifier" not in settings.routing
    assert "classifier_model" not in settings.config
    assert "classifier_two_stage" not in settings.config
    assert "classifier_timeout" not in settings.config
    assert any("classifier" in rec.message for rec in caplog.records)

    rr = RoleRouting.from_mapping({"lead": "lead-n", "classifier": "lead-n"})
    assert rr.lead == "lead-n"
    assert not hasattr(rr, "classifier")


def test_memory_role_is_first_class() -> None:
    assert "memory" in VALID_ROLES
    assert "classifier" not in VALID_ROLES
    assert WORKLOAD_ROLES.get("memory") == "memory"

    lead = _ScriptedModel("lead-m", "http://127.0.0.1:18081/v1", "ok", kv_isolated_slots=True)
    mem = _ScriptedModel("mem-m", "http://127.0.0.1:18082/v1", '{"memories": []}', kv_isolated_slots=True)
    pool = ModelPool(
        nodes={
            "lead": ModelNodeConfig("lead", lead.base_url, model=lead.name, tier="tier1", max_concurrency=2),
            "mem": ModelNodeConfig("mem", mem.base_url, model=mem.name, tier="tier2", max_concurrency=2),
        },
        routing=RoleRouting(lead="lead", memory="mem"),
        instances={"lead": lead, "mem": mem},
    )
    assert pool.role_node_name("memory") == "mem"
    route, node_name, resolved = resolve_extraction_route(pool)
    assert route is not None
    assert node_name == "mem"
    assert resolved is mem


def test_loop_guard_tier3_skips_shared_kv_and_runs_when_isolated(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Shared non-isolated KV endpoint -> returns None with 0 LLM calls.
        shared_lead = _ScriptedModel("lead-shared", "http://127.0.0.1:18090/v1", '{"stuck": true, "confidence": 0.9}', kv_isolated_slots=False)
        shared_pool = ModelPool(
            nodes={"lead": ModelNodeConfig("lead", shared_lead.base_url, model=shared_lead.name, tier="tier1", max_concurrency=2)},
            routing=RoleRouting(lead="lead"),
            instances={"lead": shared_lead},
        )
        agent_shared = make_agent(tmp_path / "shared", model=shared_lead, model_pool=shared_pool)
        runner_shared = TurnRunner(agent_shared, "loop test")
        runner_shared.loop_guard.config = LoopGuardConfig(
            rules=True, state=True, llm=True, llm_multi_slot_interval=1, llm_single_slot_interval=1
        )
        runner_shared.loop_guard._turns_without_progress = 5
        verdict_shared = await runner_shared._maybe_run_llm_loop_judge()
        assert verdict_shared is None
        assert shared_lead.calls == 0

        # 2. Isolated KV endpoint -> judge runs normally.
        iso_lead = _ScriptedModel("lead-iso", "http://127.0.0.1:18091/v1", '{"stuck": false, "confidence": 0.1}', kv_isolated_slots=True)
        iso_aux = _ScriptedModel("aux-iso", "http://127.0.0.1:18092/v1", '{"stuck": true, "confidence": 0.95, "reason": "repeat"}', kv_isolated_slots=True)
        iso_pool = ModelPool(
            nodes={
                "lead": ModelNodeConfig("lead", iso_lead.base_url, model=iso_lead.name, tier="tier1", max_concurrency=2),
                "aux": ModelNodeConfig("aux", iso_aux.base_url, model=iso_aux.name, tier="tier2", max_concurrency=2),
            },
            routing=RoleRouting(lead="lead"),
            instances={"lead": iso_lead, "aux": iso_aux},
        )
        agent_iso = make_agent(tmp_path / "iso", model=iso_lead, model_pool=iso_pool)
        runner_iso = TurnRunner(agent_iso, "loop test")
        runner_iso.loop_guard.config = LoopGuardConfig(
            rules=True, state=True, llm=True, llm_multi_slot_interval=1, llm_single_slot_interval=1
        )
        runner_iso.loop_guard._turns_without_progress = 5
        verdict_iso = await runner_iso._maybe_run_llm_loop_judge()
        assert verdict_iso is not None
        assert (iso_lead.calls + iso_aux.calls) == 1

    asyncio.run(_run())


def test_pre_compact_defers_to_wal_on_shared_kv_and_session_end_drains(tmp_path: Path) -> None:
    store = _make_memory_store(tmp_path)
    shared_lead = _ScriptedModel(
        "lead-local",
        "http://127.0.0.1:18095/v1",
        '{"memories": [{"scope": "project", "filename": "wal_fact.md", "name": "WAL Fact", "description": "Deferred note", "type": "project", "body": "Saved at session_end."}]}',
        kv_isolated_slots=False,
        max_concurrency=2,
    )
    shared_pool = ModelPool(
        nodes={"lead": ModelNodeConfig("lead", shared_lead.base_url, model=shared_lead.name, tier="tier1", max_concurrency=2)},
        routing=RoleRouting(lead="lead", memory="lead"),
        instances={"lead": shared_lead},
    )
    extractor = MemoryExtractor(enabled=True, turn_batch_turns=1)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Remember that deployment uses port 8443."},
        {"role": "assistant", "content": "Noted, deployment uses port 8443."},
    ]

    async def _run() -> None:
        # pre_compact must NOT hit shared non-isolated Lead KV; must persist to WAL.
        res_pre = await extractor.extract(
            messages=messages,
            stores=[store],
            pool=shared_pool,
            boundary="pre_compact",
            workdir=tmp_path,
        )
        assert res_pre.skipped_reason == "deferred_shared_kv"
        assert res_pre.watermark_after == len(messages)
        assert shared_lead.calls == 0
        wal_path = store.root / PENDING_EXTRACT_WAL_NAME
        assert wal_path.is_file()
        assert wal_path.stat().st_size > 0

        # session_end drains the deferred WAL and removes it cleanly.
        iso_mem = _ScriptedModel(
            "mem-iso",
            "http://127.0.0.1:18096/v1",
            '{"memories": [{"scope": "project", "filename": "wal_fact.md", "name": "WAL Fact", "description": "Deferred note", "type": "project", "body": "Deployment uses port 8443."}]}',
            kv_isolated_slots=True,
        )
        iso_pool = ModelPool(
            nodes={
                "lead": ModelNodeConfig("lead", shared_lead.base_url, model=shared_lead.name, tier="tier1", max_concurrency=2),
                "mem": ModelNodeConfig("mem", iso_mem.base_url, model=iso_mem.name, tier="tier2", max_concurrency=2),
            },
            routing=RoleRouting(lead="lead", memory="mem"),
            instances={"lead": shared_lead, "mem": iso_mem},
        )
        res_end = await extractor.extract(
            messages=messages,
            stores=[store],
            pool=iso_pool,
            boundary="session_end",
            workdir=tmp_path,
        )
        assert "wal_fact.md" in res_end.written_project
        assert iso_mem.calls == 1
        assert not wal_path.exists()

    asyncio.run(_run())


def test_auto_consolidation_skips_shared_kv_protected(tmp_path: Path) -> None:
    store = _make_memory_store(tmp_path)
    (store.root / "topic_a.md").write_text("---\ndescription: A\ntype: project\n---\nAlpha\n", encoding="utf-8")
    (store.root / "topic_b.md").write_text("---\ndescription: B\ntype: project\n---\nBeta\n", encoding="utf-8")

    shared_lead = _ScriptedModel(
        "lead-local",
        "http://127.0.0.1:18097/v1",
        '{"updates": [], "deletes": []}',
        kv_isolated_slots=False,
        max_concurrency=2,
    )
    pool = ModelPool(
        nodes={"lead": ModelNodeConfig("lead", shared_lead.base_url, model=shared_lead.name, tier="tier1", max_concurrency=2)},
        routing=RoleRouting(lead="lead", memory="lead"),
        instances={"lead": shared_lead},
    )

    res = asyncio.run(consolidate_project_store(store, pool=pool, trigger="auto", workspace_root=tmp_path))
    assert res.skipped_reason == "shared_kv_protected"
    assert shared_lead.calls == 0
