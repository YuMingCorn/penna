"""Zero-mock loopback HTTP E2E tests for the Endpoint Request Scheduler (#71 & #75B1)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.node_config import ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.model.scheduler import (
    Priority,
    SchedulerEvent,
    bind_scheduler_event_sink,
    bind_tool_timeout,
    current_task_lease,
)
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.agent.wiring import attach_subagents
from penna.runtime.core.executor import PermissionResult
from penna.runtime.core.loop import query
from penna.runtime.core.turn_lease import bind_turn_lease, pause_for_human_wait
from penna.runtime.subagent.slots import make_endpoint_slot_helpers
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry
from penna.utils import events as ev


@dataclass
class _ReqRecord:
    req_id: int
    tag: str
    messages: list[dict[str, Any]]
    start_seq: int
    end_seq: int = 0


@dataclass
class _LoopbackSSEServer:
    """Minimal real loopback HTTP/1.1 OpenAI-compatible SSE server with concurrency tracking."""

    handler: Callable[[_ReqRecord], Awaitable[list[dict[str, Any]] | tuple[int, str]]]
    server: asyncio.Server | None = None
    port: int = 0
    in_flight: int = 0
    max_in_flight: int = 0
    seq: int = 0
    records: list[_ReqRecord] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle_conn, "127.0.0.1", 0)
        sockets = self.server.sockets or []
        self.port = int(sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head_text = raw_head.decode("latin-1")
            lines = head_text.split("\r\n")
            req_line = lines[0]
            content_len = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            body = await reader.readexactly(content_len) if content_len > 0 else b""
            if "POST /v1/chat/completions" not in req_line:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            payload = json.loads(body.decode("utf-8"))
            messages = payload.get("messages") or []
            tag = _extract_tag(messages)
            self.seq += 1
            rec = _ReqRecord(req_id=len(self.records) + 1, tag=tag, messages=messages, start_seq=self.seq)
            self.records.append(rec)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.events.append(f"start:{tag}")
            try:
                result = await self.handler(rec)
                if isinstance(result, tuple):
                    code, msg = result
                    err_body = json.dumps({"error": {"message": msg}}).encode("utf-8")
                    hdr = (
                        f"HTTP/1.1 {code} Error\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(err_body)}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("latin-1")
                    writer.write(hdr + err_body)
                    await writer.drain()
                    return
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"Connection: close\r\n\r\n"
                )
                for chunk in result:
                    data = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
                    writer.write(data)
                    await writer.drain()
                writer.write(b"data: [DONE]\n\n")
                await writer.drain()
            finally:
                self.seq += 1
                rec.end_seq = self.seq
                self.in_flight -= 1
                self.events.append(f"end:{tag}")
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            return
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError, OSError):
                return
            if task is not None:
                self._tasks.discard(task)


def _extract_tag(messages: list[dict[str, Any]]) -> str:
    for m in messages:
        content = m.get("content")
        if isinstance(content, str) and "TAG:" in content:
            idx = content.index("TAG:") + 4
            return content[idx:].split()[0].strip()
    return "unknown"


def _text_chunks(text: str) -> list[dict[str, Any]]:
    return [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        },
    ]


def _tool_chunks(call_id: str, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 6, "total_tokens": 14},
        },
    ]


def _multi_tool_chunks(calls: list[tuple[str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    tcs = [
        {
            "index": i,
            "id": cid,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for i, (cid, name, args) in enumerate(calls)
    ]
    return [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": tcs}, "finish_reason": None}]},
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
        },
    ]


def _has_tool_result(messages: list[dict[str, Any]]) -> bool:
    return any(m.get("role") == "tool" for m in messages)


def _make_pool(
    name: str,
    base_url: str,
    *,
    engine: str = "llamacpp",
    max_concurrency: int = 1,
    extra_nodes: dict[str, ModelNodeConfig] | None = None,
    fallback_order: list[str] | None = None,
) -> ModelPool:
    nodes: dict[str, ModelNodeConfig] = {
        name: ModelNodeConfig(
            name=name,
            base_url=base_url,
            model="test-model",
            api_key="local",
            engine=engine,
            max_concurrency=max_concurrency,
        )
    }
    if extra_nodes:
        nodes.update(extra_nodes)
    pool = ModelPool(
        nodes,
        routing=RoleRouting(lead=name, subagent=name, memory=name),
        fallback_order=fallback_order or [],
    )
    for node_name, cfg in nodes.items():
        m = pool.models[node_name]
        if isinstance(m, OpenAIModel):
            m.endpoint.detected_dialect = cfg.engine
    return pool


def _make_lead(
    workdir: Path,
    pool: ModelPool,
    *,
    tools: ToolRegistry | None = None,
    config: RunConfig | None = None,
) -> Agent:
    services = RuntimeServices.minimal(workdir, model_pool=pool)
    return Agent.create(
        workdir,
        pool.for_role("lead"),
        Session(workdir / f"lead_{id(pool)}.jsonl"),
        services=services,
        tools=tools,
        config=config,
    )


async def _collect_text(prompt: str, agent: Agent) -> str:
    final = ""
    async for e in query(prompt, agent):
        if isinstance(e, ev.Done):
            final = e.final_text
    return final


async def _drive_query(agent: Agent, prompt: str) -> ev.Done | None:
    done: ev.Done | None = None
    async for e in query(prompt, agent):
        if isinstance(e, ev.Done):
            done = e
    return done


async def _allow_all(_req: ev.PermissionRequest) -> PermissionResult:
    return PermissionResult(True)


def test_e2e_n1_lead_and_background_serialized_and_soft_yield(tmp_path: Path) -> None:
    async def _run() -> None:
        bg_first_started = asyncio.Event()
        lead_queued = asyncio.Event()
        release_bg_turn1 = asyncio.Event()
        bg_turn = 0

        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            nonlocal bg_turn
            if rec.tag == "BG":
                bg_turn += 1
                if bg_turn == 1:
                    bg_first_started.set()
                    await lead_queued.wait()
                    await release_bg_turn1.wait()
                    return _tool_chunks("c_bg_1", "EchoTool", {"text": "step1"})
                return _text_chunks("bg-done")
            return _text_chunks("lead-done")

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool = _make_pool("local", srv.base_url, engine="llamacpp", max_concurrency=1)
        lead: Agent | None = None
        bg: Agent | None = None
        try:
            pool.scheduler._kv_hot_window_s = 0.0
            sched_events: list[SchedulerEvent] = []
            pool.scheduler.add_listener(sched_events.append)

            async def _echo(args: dict[str, Any], _ctx: ToolContext) -> ToolOutput:
                return ToolOutput(str(args.get("text", "")))

            reg = ToolRegistry()
            reg.add(
                Tool(
                    name="EchoTool",
                    description="echo",
                    parameters={"type": "object", "properties": {"text": {"type": "string"}}},
                    run=_echo,
                    read_only=True,
                )
            )
            lead = _make_lead(tmp_path, pool, tools=reg)
            bg = lead.spawn_child("bg1", tools=reg, max_turns=4)

            _, drive_with_slot = make_endpoint_slot_helpers(
                lead,
                pool.lead_endpoint(),
                None,
                shared_with_lead=True,
                drive=lambda child, p, c, f, pr: _drive_query(child, p),
                child_model=bg.scope.model,
            )

            bg_task = asyncio.create_task(
                drive_with_slot(bg, "TAG:BG work", _allow_all, None, None, is_background=True)
            )
            await bg_first_started.wait()
            lead_task = asyncio.create_task(_collect_text("TAG:LEAD hi", lead))
            await asyncio.sleep(0)
            lead_queued.set()
            release_bg_turn1.set()
            lead_res, bg_done = await asyncio.gather(lead_task, bg_task)

            assert lead_res == "lead-done"
            assert bg_done is not None and bg_done.final_text == "bg-done"
            assert srv.max_in_flight == 1
            assert srv.events == ["start:BG", "end:BG", "start:LEAD", "end:LEAD", "start:BG", "end:BG"]
            assert any(e.kind == "queue_yielded" for e in sched_events)
            assert any(e.kind == "queue_acquired" and e.resumed for e in sched_events)
        finally:
            if bg is not None:
                bg.scope.session.close()
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_sync_nested_handoff_and_n1_fanout(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            if rec.tag == "LEAD":
                if not _has_tool_result(rec.messages):
                    return _multi_tool_chunks([
                        ("f1", "Agent", {"prompt": "TAG:S1 do", "description": "s1", "background": False}),
                        ("f2", "Agent", {"prompt": "TAG:S2 do", "description": "s2", "background": False}),
                        ("f3", "Agent", {"prompt": "TAG:S3 do", "description": "s3", "background": False}),
                    ])
                return _text_chunks("lead-after-fanout")
            if rec.tag == "S1":
                if not _has_tool_result(rec.messages):
                    return _tool_chunks(
                        "n1",
                        "Agent",
                        {"prompt": "TAG:S1_NEST nested", "description": "nest", "background": False},
                    )
                return _text_chunks("s1-done")
            return _text_chunks(f"{rec.tag}-done")

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool = _make_pool("local", srv.base_url, engine="llamacpp", max_concurrency=1)
        lead: Agent | None = None
        try:
            lead = _make_lead(
                tmp_path,
                pool,
                config=RunConfig(max_depth=3, default_subagent_background=False),
            )
            attach_subagents(lead, max_turns=6)
            res = await _collect_text("TAG:LEAD start", lead)
            assert res == "lead-after-fanout"
            assert srv.max_in_flight == 1
            s1_starts = [i for i, x in enumerate(srv.events) if x == "start:S1"]
            s1_ends = [i for i, x in enumerate(srv.events) if x == "end:S1"]
            assert len(s1_starts) == 2
            between = srv.events[s1_starts[0]:s1_ends[-1] + 1]
            assert not any("S2" in x or "S3" in x for x in between)
            assert pool.scheduler.active_count(f"http://127.0.0.1:{srv.port}") == 0
        finally:
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_human_wait_grace_expiry_releases_and_reacquires(tmp_path: Path) -> None:
    async def _run() -> None:
        bg_completed = asyncio.Event()
        human_released = asyncio.Event()

        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            return _text_chunks(f"{rec.tag}-ok")

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool = _make_pool("local", srv.base_url, engine="llamacpp", max_concurrency=1)
        lead: Agent | None = None
        bg: Agent | None = None
        try:
            lead = _make_lead(tmp_path, pool)
            bg = lead.spawn_child("bg_h", max_turns=2)

            async def _bg() -> None:
                async with pool.scheduler.acquire(
                    f"http://127.0.0.1:{srv.port}",
                    capacity=1,
                    priority=Priority.P2,
                    task_id="bg_h",
                ):
                    res = await _collect_text("TAG:BG_H run", bg)
                    assert res == "BG_H-ok"
                    bg_completed.set()

            async with bind_turn_lease(lead) as lead_lease:
                assert lead_lease is not None
                t_bg = asyncio.create_task(_bg())
                await asyncio.sleep(0)
                async with pause_for_human_wait(lead, grace_s=0.01):
                    await bg_completed.wait()
                    human_released.set()
                assert human_released.is_set()
                assert lead_lease.holding_slot is True
                assert lead_lease.resumed is True
                await t_bg
            assert await _collect_text("TAG:LEAD_H after", lead) == "LEAD_H-ok"
            assert srv.max_in_flight == 1
        finally:
            if bg is not None:
                bg.scope.session.close()
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_queue_wait_excluded_from_subagent_timeout(tmp_path: Path) -> None:
    async def _run() -> None:
        lead_entered = asyncio.Event()
        release_lead = asyncio.Event()

        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            if rec.tag == "SLOW_LEAD":
                lead_entered.set()
                await release_lead.wait()
                return _text_chunks("lead-ok")
            return _text_chunks("sub-ok")

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool = _make_pool("local", srv.base_url, engine="llamacpp", max_concurrency=1)
        lead: Agent | None = None
        sub: Agent | None = None
        try:
            pool.scheduler._kv_hot_window_s = 0.0
            lead = _make_lead(tmp_path, pool)
            sub = lead.spawn_child("sub_t", max_turns=2)
            t_lead = asyncio.create_task(_collect_text("TAG:SLOW_LEAD wait", lead))
            await lead_entered.wait()

            sub_enqueued = asyncio.Event()

            def _on_event(event: SchedulerEvent) -> None:
                if event.kind == "queue_enqueued" and event.task_id == "sub_t":
                    sub_enqueued.set()

            async def _release_soon() -> None:
                await sub_enqueued.wait()
                await asyncio.sleep(2.2)
                release_lead.set()

            rt = asyncio.create_task(_release_soon())
            waited: list[float] = []

            async with asyncio.timeout(2.0) as to_ctx:
                with bind_tool_timeout(to_ctx), bind_scheduler_event_sink(_on_event):
                    async with pool.scheduler.acquire(
                        f"http://127.0.0.1:{srv.port}",
                        capacity=1,
                        priority=Priority.P2,
                        task_id="sub_t",
                    ) as lease:
                        out = await _collect_text("TAG:SUB_T run", sub)
                        waited.append(lease.queue_wait_ms)

            await asyncio.gather(t_lead, rt)
            assert out == "sub-ok"
            assert waited and waited[0] >= 2000.0
        finally:
            if sub is not None:
                sub.scope.session.close()
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_kv_isolated_bypass_and_n_ge_2_cap(tmp_path: Path) -> None:
    async def _run() -> None:
        two_in = asyncio.Event()
        release_all = asyncio.Event()

        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            if srv.in_flight >= 2:
                two_in.set()
            await release_all.wait()
            return _text_chunks(f"{rec.tag}-ok")

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool_iso = _make_pool("cloud", srv.base_url, engine="vllm", max_concurrency=2)
        pool3 = _make_pool("local3", srv.base_url, engine="llamacpp", max_concurrency=3)
        lead_iso: Agent | None = None
        bg_iso: Agent | None = None
        try:
            lead_iso = _make_lead(tmp_path, pool_iso)
            bg_iso = lead_iso.spawn_child("bg_iso", max_turns=2)
            t1 = asyncio.create_task(_collect_text("TAG:ISO1 hi", lead_iso))
            t2 = asyncio.create_task(_collect_text("TAG:ISO2 hi", bg_iso))
            await two_in.wait()
            release_all.set()
            await asyncio.gather(t1, t2)
            assert srv.max_in_flight >= 2

            two_in.clear()
            release_all.clear()
            key3 = f"http://127.0.0.1:{srv.port}"
            bg_entered: list[str] = []

            async def _bg3(name: str) -> None:
                async with pool3.scheduler.acquire(key3, capacity=3, priority=Priority.P2, task_id=name):
                    bg_entered.append(name)
                    await release_all.wait()

            b1 = asyncio.create_task(_bg3("b1"))
            b2 = asyncio.create_task(_bg3("b2"))
            b3 = asyncio.create_task(_bg3("b3"))
            await asyncio.sleep(0)
            assert len(bg_entered) == 2
            async with pool3.scheduler.acquire(key3, capacity=3, priority=Priority.P0, task_id="lead"):
                assert pool3.scheduler.active_count(key3) == 3
            release_all.set()
            await asyncio.gather(b1, b2, b3)
        finally:
            if bg_iso is not None:
                bg_iso.scope.session.close()
            if lead_iso is not None:
                lead_iso.scope.session.close()
            await pool_iso.aclose()
            await pool3.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_failover_switches_endpoint_without_leak(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _fail_handler(_rec: _ReqRecord) -> tuple[int, str]:
            return (503, "primary unavailable")

        async def _ok_handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            return _text_chunks(f"failover-{rec.tag}")

        srv_a = _LoopbackSSEServer(_fail_handler)
        srv_b = _LoopbackSSEServer(_ok_handler)
        await srv_a.start()
        await srv_b.start()
        pool = _make_pool(
            "node_a",
            srv_a.base_url,
            engine="llamacpp",
            max_concurrency=1,
            extra_nodes={
                "node_b": ModelNodeConfig(
                    name="node_b",
                    base_url=srv_b.base_url,
                    model="test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=1,
                )
            },
            fallback_order=["node_b"],
        )
        lead: Agent | None = None
        try:
            lead = _make_lead(tmp_path, pool)
            out = await _collect_text("TAG:FO hello", lead)
            assert out == "failover-FO"
            assert current_task_lease() is None
            assert pool.scheduler.active_count(f"http://127.0.0.1:{srv_a.port}") == 0
            assert pool.scheduler.active_count(f"http://127.0.0.1:{srv_b.port}") == 0
        finally:
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv_a.close()
            await srv_b.close()

    asyncio.run(_run())


def test_e2e_prefix_affinity_and_aging_over_real_endpoint(tmp_path: Path) -> None:
    async def _run() -> None:
        order: list[str] = []
        held = asyncio.Event()
        release = asyncio.Event()

        async def _handler(rec: _ReqRecord) -> list[dict[str, Any]]:
            order.append(rec.tag)
            if rec.tag == "HEAD":
                held.set()
                await release.wait()
            return _text_chunks(rec.tag)

        srv = _LoopbackSSEServer(_handler)
        await srv.start()
        pool = _make_pool("local", srv.base_url, engine="llamacpp", max_concurrency=1)
        lead: Agent | None = None
        try:
            now = [10.0]
            pool.scheduler._clock = lambda: now[0]
            pool.scheduler._aging_threshold_s = 15.0
            pool.scheduler._kv_hot_window_s = 0.0
            key = f"http://127.0.0.1:{srv.port}"
            lead = _make_lead(tmp_path, pool)

            async def _req(tag: str, prio: Priority, px: str) -> None:
                child = lead.spawn_child(f"c_{tag}_{len(order)}", max_turns=2)
                try:
                    async with pool.scheduler.acquire(key, capacity=1, priority=prio, prefix_hash=px, task_id=tag):
                        await _collect_text(f"TAG:{tag} hi", child)
                finally:
                    child.scope.session.close()

            h = asyncio.create_task(_req("HEAD", Priority.P0, "prefixA"))
            await held.wait()
            t_other = asyncio.create_task(_req("OTHER", Priority.P2, "prefixB"))
            await asyncio.sleep(0)
            now[0] += 1.0
            t_match = asyncio.create_task(_req("MATCH", Priority.P2, "prefixA"))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(h, t_other, t_match)
            assert order == ["HEAD", "MATCH", "OTHER"]

            order.clear()
            held.clear()
            release.clear()
            h2 = asyncio.create_task(_req("HEAD", Priority.P0, "prefixA"))
            await held.wait()
            t_old = asyncio.create_task(_req("OLD_B", Priority.P2, "prefixB"))
            await asyncio.sleep(0)
            now[0] += 20.0
            t_fresh = asyncio.create_task(_req("FRESH_A", Priority.P2, "prefixA"))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(h2, t_old, t_fresh)
            assert order == ["HEAD", "OLD_B", "FRESH_A"]
        finally:
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())
