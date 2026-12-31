"""Zero-mock loopback HTTP E2E tests for the 2x2 topology stability matrix (Issue #86)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from penna.context.session import Session
from penna.context.settings import Settings
from penna.model.client import OpenAIModel
from penna.model.dispatch import pick_subagent_node
from penna.model.endpoint import Endpoint, build_speed_map
from penna.model.node_config import ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.model.scheduler import (
    Priority,
    SchedulerEvent,
    current_task_lease,
    scheduler_endpoint_key,
)
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.core.executor import PermissionResult
from penna.runtime.core.loop import query
from penna.runtime.subagent.slots import make_endpoint_slot_helpers
from penna.task.runner import BackgroundTaskRunner, JoinBarrier
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry
from penna.utils import events as ev

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def _common_prefix_len(a: list[str], b: list[str]) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _tokenize_request(tools: list[object], messages: list[dict[str, object]]) -> list[str]:
    tokens: list[str] = ["<|tools|>"]
    tokens.extend(_TOKEN_RE.findall(json.dumps(tools, sort_keys=True, ensure_ascii=False)))
    for msg in messages:
        tokens.append("<|msg|>")
        tokens.extend(_TOKEN_RE.findall(json.dumps(msg, sort_keys=True, ensure_ascii=False)))
    return tokens


@dataclass
class _ReqRecord:
    req_id: int
    tag: str
    messages: list[dict[str, object]]
    prompt_tokens: int
    cached_tokens: int
    start_seq: int
    end_seq: int = 0


HandlerResult = list[dict[str, object]] | tuple[int, str]
RequestHandler = Callable[[_ReqRecord], Awaitable[HandlerResult]]


@dataclass
class _TopologyLoopbackServer:
    """Real loopback HTTP/1.1 OpenAI-compatible SSE server with LCP KV slot simulation."""

    handler: RequestHandler
    kv_slots: int = 1
    n_ctx: int = 65_536
    model: str = "topo-test-model"
    server: asyncio.Server | None = None
    port: int = 0
    in_flight: int = 0
    max_in_flight: int = 0
    seq: int = 0
    records: list[_ReqRecord] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    cache_hits: list[int] = field(default_factory=list)
    _slot_tokens: list[list[str]] = field(default_factory=list)
    _slot_last_used: list[int] = field(default_factory=list)
    _tick: int = 0
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.kv_slots = max(1, int(self.kv_slots))
        self._slot_tokens = [[] for _ in range(self.kv_slots)]
        self._slot_last_used = [0] * self.kv_slots

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def endpoint_key(self) -> str:
        return scheduler_endpoint_key(self.base_url)

    def _update_kv(self, tokens: list[str]) -> int:
        prefixes = [_common_prefix_len(slot, tokens) for slot in self._slot_tokens]
        chosen = max(
            range(self.kv_slots),
            key=lambda idx: (prefixes[idx], -self._slot_last_used[idx], -idx),
        )
        cached = prefixes[chosen]
        self._tick += 1
        self._slot_tokens[chosen] = tokens
        self._slot_last_used[chosen] = self._tick
        return cached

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

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = "OK" if status == 200 else "Error"
        hdr = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(hdr + body)
        await writer.drain()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head.decode("latin-1").split("\r\n")
            req_line = lines[0]
            content_len = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            body = await reader.readexactly(content_len) if content_len > 0 else b""
            parts = req_line.split()
            method = parts[0] if len(parts) >= 1 else ""
            raw_path = parts[1].split("?", 1)[0].rstrip("/") if len(parts) >= 2 else ""

            if method == "GET" and raw_path == "/props":
                await self._send_json(
                    writer,
                    200,
                    {
                        "total_slots": self.kv_slots,
                        "default_generation_settings": {"n_ctx": self.n_ctx},
                    },
                )
                return
            if method == "GET" and raw_path == "/v1/models":
                await self._send_json(
                    writer,
                    200,
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": self.model,
                                "object": "model",
                                "owned_by": "llamacpp",
                                "max_model_len": self.n_ctx,
                            }
                        ],
                    },
                )
                return
            if method != "POST" or not raw_path.endswith("/chat/completions"):
                await self._send_json(writer, 404, {"error": {"message": "not found"}})
                return

            parsed: object = json.loads(body.decode("utf-8")) if body else {}
            payload = parsed if isinstance(parsed, dict) else {}
            raw_messages = payload.get("messages")
            messages: list[dict[str, object]] = (
                [m for m in raw_messages if isinstance(m, dict)] if isinstance(raw_messages, list) else []
            )
            raw_tools = payload.get("tools")
            tools: list[object] = list(raw_tools) if isinstance(raw_tools, list) else []

            tokens = _tokenize_request(tools, messages)
            prompt_tokens = max(1, len(tokens))
            cached_tokens = min(self._update_kv(tokens), prompt_tokens)
            tag = _extract_tag(messages)
            self.seq += 1
            rec = _ReqRecord(
                req_id=len(self.records) + 1,
                tag=tag,
                messages=messages,
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                start_seq=self.seq,
            )
            self.records.append(rec)
            self.cache_hits.append(cached_tokens)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.events.append(f"start:{tag}")
            try:
                result = await self.handler(rec)
                if isinstance(result, tuple):
                    code, msg = result
                    await self._send_json(writer, code, {"error": {"message": msg}})
                    return
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"Connection: close\r\n\r\n"
                )
                for chunk in result:
                    writer.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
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
                pass
            if task is not None:
                self._tasks.discard(task)


def _extract_tag(messages: list[dict[str, object]]) -> str:
    for m in reversed(messages):
        content = m.get("content")
        if isinstance(content, str) and "TAG:" in content:
            idx = content.index("TAG:") + 4
            return content[idx:].split()[0].strip()
    return "unknown"


def _text_chunks(rec: _ReqRecord, text: str) -> list[dict[str, object]]:
    comp_tokens = max(1, len(text) // 4)
    return [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": rec.prompt_tokens,
                "completion_tokens": comp_tokens,
                "total_tokens": rec.prompt_tokens + comp_tokens,
                "prompt_tokens_details": {"cached_tokens": rec.cached_tokens},
            },
            "timings": {"cache_n": rec.cached_tokens, "prompt_n": rec.prompt_tokens - rec.cached_tokens},
        },
    ]


def _tool_chunks(rec: _ReqRecord, call_id: str, name: str, args: dict[str, object]) -> list[dict[str, object]]:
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
            "usage": {
                "prompt_tokens": rec.prompt_tokens,
                "completion_tokens": 6,
                "total_tokens": rec.prompt_tokens + 6,
                "prompt_tokens_details": {"cached_tokens": rec.cached_tokens},
            },
            "timings": {"cache_n": rec.cached_tokens, "prompt_n": rec.prompt_tokens - rec.cached_tokens},
        },
    ]


def _make_pool(
    nodes: dict[str, ModelNodeConfig],
    *,
    lead: str,
    subagent: str = "",
    fallback_order: list[str] | None = None,
) -> ModelPool:
    pool = ModelPool(
        nodes,
        routing=RoleRouting(lead=lead, subagent=subagent or lead, memory=lead),
        fallback_order=fallback_order or [],
    )
    for name, cfg in nodes.items():
        m = pool.models[name]
        if isinstance(m, OpenAIModel):
            m.endpoint.detected_dialect = cfg.engine
    return pool


def _make_lead(
    workdir: Path,
    pool: ModelPool,
    *,
    name: str = "lead",
    tools: ToolRegistry | None = None,
    config: RunConfig | None = None,
) -> Agent:
    services = RuntimeServices.minimal(workdir, model_pool=pool)
    return Agent.create(
        workdir,
        pool.for_role("lead"),
        Session(workdir / f"{name}_{id(pool)}.jsonl"),
        services=services,
        tools=tools,
        config=config,
    )


async def _collect_text(prompt: str, agent: Agent, *, notices: list[str] | None = None) -> str:
    final = ""
    async for e in query(prompt, agent):
        if isinstance(e, ev.Notice) and notices is not None:
            notices.append(e.text)
        elif isinstance(e, ev.Done):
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


def _assert_clean_pool(pool: ModelPool) -> None:
    """Assert zero leaked scheduler leases/waiters across ALL generations and zero endpoint leaks."""
    assert current_task_lease() is None
    for (gen, ep_key), q in list(pool.scheduler._queues.items()):
        assert q.active_total == 0, f"leaked active leases on gen={gen} key={ep_key}: {q.active_total}"
        q._drop_done_waiters()
        assert q.waiters == [], f"leaked waiters on gen={gen} key={ep_key}: {len(q.waiters)}"
    seen: set[int] = set()
    for model in pool.models.values():
        if isinstance(model, OpenAIModel):
            ep: Endpoint = model.endpoint
            if id(ep) in seen:
                continue
            seen.add(id(ep))
            assert ep.reserved == 0, f"leaked endpoint reservation: {ep.reserved}"
            assert ep.semaphore.active == 0, f"leaked endpoint semaphore: {ep.semaphore.active}"
            assert ep.subagent_semaphore.active == 0, f"leaked subagent semaphore: {ep.subagent_semaphore.active}"
            assert ep.background_subagent_semaphore.active == 0, (
                f"leaked bg subagent semaphore: {ep.background_subagent_semaphore.active}"
            )


def _make_echo_registry() -> ToolRegistry:
    async def _echo(args: dict[str, object], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput(str(args.get("text", "")))

    reg = ToolRegistry()
    reg.add(
        Tool(
            name="EchoTool",
            description="echo text",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            run=_echo,
            read_only=True,
        )
    )
    return reg


def test_e2e_topology_1n_1s_shared_kv_and_clean_teardown(tmp_path: Path) -> None:
    async def _run() -> None:
        bg_started = asyncio.Event()
        lead_queued = asyncio.Event()
        release_bg = asyncio.Event()
        bg_turn = 0

        async def _handler(rec: _ReqRecord) -> HandlerResult:
            nonlocal bg_turn
            if rec.tag == "BG":
                bg_turn += 1
                if bg_turn == 1:
                    bg_started.set()
                    await lead_queued.wait()
                    await release_bg.wait()
                    return _tool_chunks(rec, "c_bg_1", "EchoTool", {"text": "step1"})
                return _text_chunks(rec, "bg-done")
            return _text_chunks(rec, f"lead-reply-{rec.req_id}")

        srv = _TopologyLoopbackServer(_handler, kv_slots=1)
        await srv.start()
        pool = _make_pool(
            {
                "n1": ModelNodeConfig(
                    name="n1",
                    base_url=srv.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=1,
                )
            },
            lead="n1",
        )
        lead: Agent | None = None
        bg: Agent | None = None
        try:
            sched_events: list[SchedulerEvent] = []
            lead_enqueued = asyncio.Event()
            reg = _make_echo_registry()
            lead = _make_lead(tmp_path, pool, name="lead_1n1s", tools=reg)
            bg = lead.spawn_child("bg_1n1s", tools=reg, max_turns=4)

            def _on_sched(event: SchedulerEvent) -> None:
                sched_events.append(event)
                if event.kind == "queue_enqueued" and event.task_id == lead.scope.name:
                    lead_enqueued.set()

            pool.scheduler.add_listener(_on_sched)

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
            await asyncio.wait_for(bg_started.wait(), timeout=2.0)
            lead_task = asyncio.create_task(_collect_text("TAG:LEAD turn1", lead))
            await asyncio.wait_for(lead_enqueued.wait(), timeout=2.0)
            lead_queued.set()
            release_bg.set()
            lead_res, bg_done = await asyncio.gather(lead_task, bg_task)

            assert lead_res.startswith("lead-reply-")
            assert bg_done is not None and bg_done.final_text == "bg-done"
            assert srv.max_in_flight == 1
            assert any(e.kind == "queue_yielded" for e in sched_events)

            # Multi-turn Lead request should hit the shared KV prefix cache.
            turn2_out = await _collect_text("TAG:LEAD turn2", lead)
            assert turn2_out.startswith("lead-reply-")
            lead_recs = [r for r in srv.records if r.tag == "LEAD"]
            assert len(lead_recs) >= 2
            assert lead_recs[-1].cached_tokens > 0
            _assert_clean_pool(pool)
        finally:
            if bg is not None:
                bg.scope.session.close()
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv.close()

    asyncio.run(_run())


def test_e2e_topology_1n_ms_llamacpp_vs_vllm_isolation(tmp_path: Path) -> None:
    async def _run() -> None:
        release_bg = asyncio.Event()
        two_bg_entered = asyncio.Event()
        third_bg_enqueued = asyncio.Event()
        release_llama_sibs = asyncio.Event()
        release_vllm = asyncio.Event()
        two_vllm_in = asyncio.Event()
        llama_sib_started = asyncio.Event()

        async def _handler_llama_cap(rec: _ReqRecord) -> HandlerResult:
            return _text_chunks(rec, f"{rec.tag}-ok")

        async def _handler_llama_sib(rec: _ReqRecord) -> HandlerResult:
            if not llama_sib_started.is_set():
                llama_sib_started.set()
                await release_llama_sibs.wait()
            return _text_chunks(rec, f"{rec.tag}-ok")

        async def _handler_vllm(rec: _ReqRecord) -> HandlerResult:
            if srv_vllm.in_flight >= 2:
                two_vllm_in.set()
            await release_vllm.wait()
            return _text_chunks(rec, f"{rec.tag}-ok")

        srv_llama = _TopologyLoopbackServer(_handler_llama_cap, kv_slots=3)
        srv_llama_sib = _TopologyLoopbackServer(_handler_llama_sib, kv_slots=2)
        srv_vllm = _TopologyLoopbackServer(_handler_vllm, kv_slots=3)
        await srv_llama.start()
        await srv_llama_sib.start()
        await srv_vllm.start()
        pool_llama = _make_pool(
            {
                "llama3": ModelNodeConfig(
                    name="llama3",
                    base_url=srv_llama.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=3,
                )
            },
            lead="llama3",
        )
        pool_llama_sib = _make_pool(
            {
                "llama2": ModelNodeConfig(
                    name="llama2",
                    base_url=srv_llama_sib.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=2,
                )
            },
            lead="llama2",
        )
        pool_vllm = _make_pool(
            {
                "vllm3": ModelNodeConfig(
                    name="vllm3",
                    base_url=srv_vllm.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="vllm",
                    max_concurrency=3,
                )
            },
            lead="vllm3",
        )
        lead_llama: Agent | None = None
        sib_a: Agent | None = None
        sib_b: Agent | None = None
        lead_vllm: Agent | None = None
        bg_vllm: Agent | None = None
        try:
            # Verify isolation flags differ between llamacpp and vllm.
            llama_key, llama_cap, llama_iso = pool_llama.scheduler_target_for(pool_llama.models["llama3"])
            assert llama_iso is False and llama_cap == 3
            _, vllm_cap, vllm_iso = pool_vllm.scheduler_target_for(pool_vllm.models["vllm3"])
            assert vllm_iso is True and vllm_cap == 3

            # Part A1: llamacpp reserves 1 Lead slot (bg capped at capacity - 1 = 2) and FanoutGroup cap.
            bg_entered: list[str] = []

            def _on_llama_sched(event: SchedulerEvent) -> None:
                if event.kind == "queue_enqueued" and event.task_id in ("b1", "b2", "b3"):
                    third_bg_enqueued.set()

            pool_llama.scheduler.add_listener(_on_llama_sched)

            async def _bg(name: str) -> None:
                async with pool_llama.scheduler.acquire(
                    llama_key, capacity=3, priority=Priority.P2, task_id=name
                ):
                    bg_entered.append(name)
                    if len(bg_entered) == 2:
                        two_bg_entered.set()
                    await release_bg.wait()

            b1 = asyncio.create_task(_bg("b1"))
            b2 = asyncio.create_task(_bg("b2"))
            b3 = asyncio.create_task(_bg("b3"))
            await asyncio.wait_for(two_bg_entered.wait(), timeout=2.0)
            await asyncio.wait_for(third_bg_enqueued.wait(), timeout=2.0)
            assert len(bg_entered) == 2

            async with pool_llama.scheduler.acquire(
                llama_key, capacity=3, priority=Priority.P0, task_id="lead_llama"
            ) as parent_lease:
                assert pool_llama.scheduler.active_count(llama_key) == 3
                async with pool_llama.scheduler.fanout_group(parent_lease, expected_count=3) as group:
                    assert group.max_parallel == 2

            release_bg.set()
            await asyncio.gather(b1, b2, b3)

            # Part A2: llamacpp 2-slot FanoutGroup serializes two concurrent siblings over real loopback HTTP.
            llama2_key, _, _ = pool_llama_sib.scheduler_target_for(pool_llama_sib.models["llama2"])
            lead_llama = _make_lead(tmp_path, pool_llama_sib, name="lead_llama_sib")
            sib_a = lead_llama.spawn_child("llama_sib_a", max_turns=2)
            sib_b = lead_llama.spawn_child("llama_sib_b", max_turns=2)

            async with pool_llama_sib.scheduler.acquire(
                llama2_key, capacity=2, priority=Priority.P0, task_id="lead_llama_fan"
            ) as single_lease:
                async with pool_llama_sib.scheduler.fanout_group(single_lease, expected_count=2) as group1:
                    assert group1.max_parallel == 1

                    async def _run_llama_sib(child: Agent, tag: str) -> str:
                        async with group1.acquire_sibling(prefix_hash="px", task_id=child.scope.name):
                            return await _collect_text(f"TAG:{tag} hi", child)

                    sa_task = asyncio.create_task(_run_llama_sib(sib_a, "LS1"))
                    sb_task = asyncio.create_task(_run_llama_sib(sib_b, "LS2"))
                    await asyncio.wait_for(llama_sib_started.wait(), timeout=2.0)
                    release_llama_sibs.set()
                    out_a, out_b = await asyncio.gather(sa_task, sb_task)

            assert out_a == "LS1-ok" and out_b == "LS2-ok"
            assert srv_llama_sib.max_in_flight == 1

            # Part B: vllm bypasses shared-KV queue and runs two concurrent siblings in parallel over HTTP.
            lead_vllm = _make_lead(tmp_path, pool_vllm, name="lead_vllm")
            bg_vllm = lead_vllm.spawn_child("bg_vllm", max_turns=2)
            t1 = asyncio.create_task(_collect_text("TAG:V1 hi", lead_vllm))
            t2 = asyncio.create_task(_collect_text("TAG:V2 hi", bg_vllm))
            await asyncio.wait_for(two_vllm_in.wait(), timeout=2.0)
            release_vllm.set()
            out1, out2 = await asyncio.gather(t1, t2)
            assert out1 == "V1-ok" and out2 == "V2-ok"
            assert srv_vllm.max_in_flight == 2

            _assert_clean_pool(pool_llama)
            _assert_clean_pool(pool_llama_sib)
            _assert_clean_pool(pool_vllm)
        finally:
            for ag in (sib_a, sib_b, lead_llama, bg_vllm, lead_vllm):
                if ag is not None:
                    ag.scope.session.close()
            await pool_llama.aclose()
            await pool_llama_sib.aclose()
            await pool_vllm.aclose()
            await srv_llama.close()
            await srv_llama_sib.close()
            await srv_vllm.close()

    asyncio.run(_run())


def test_e2e_topology_mn_1s_ewma_failover_and_mid_turn_reload(tmp_path: Path) -> None:
    async def _run() -> None:
        held_old_gen = asyncio.Event()
        release_old_gen = asyncio.Event()

        async def _handler_a(_rec: _ReqRecord) -> HandlerResult:
            return (503, "node_a overloaded")

        async def _handler_b(rec: _ReqRecord) -> HandlerResult:
            if rec.tag == "DRAIN":
                held_old_gen.set()
                await release_old_gen.wait()
            return _text_chunks(rec, f"b-{rec.tag}")

        srv_a = _TopologyLoopbackServer(_handler_a, kv_slots=1)
        srv_b = _TopologyLoopbackServer(_handler_b, kv_slots=1)
        await srv_a.start()
        await srv_b.start()
        pool = _make_pool(
            {
                "node_a": ModelNodeConfig(
                    name="node_a",
                    base_url=srv_a.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=1,
                ),
                "node_b": ModelNodeConfig(
                    name="node_b",
                    base_url=srv_b.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=1,
                ),
            },
            lead="node_a",
            fallback_order=["node_b"],
        )
        lead: Agent | None = None
        try:
            # Deterministic EWMA latency seeding (no wall-clock sleeps).
            model_a = pool.models["node_a"]
            model_b = pool.models["node_b"]
            assert isinstance(model_a, OpenAIModel) and isinstance(model_b, OpenAIModel)
            model_a.endpoint.record_latency(0.400, alpha=1.0)
            model_b.endpoint.record_latency(0.050, alpha=1.0)
            speed_map = build_speed_map(
                ["node_a", "node_b"],
                pool.models,
                lambda m: m.endpoint if isinstance(m, OpenAIModel) else None,
            )
            assert speed_map is not None
            assert speed_map["node_b"] < speed_map["node_a"]
            chosen = pick_subagent_node(
                pool, ["node_a", "node_b"], preferred_tiers=("tier1", "tier2"), background=False
            )
            assert chosen == "node_b"

            # Trigger 503 burst to open node_a circuit breaker and failover to node_b.
            failover_notices: list[str] = []
            async def _instant_sleep(_s: float) -> None:
                await asyncio.sleep(0)

            pool.sleep = _instant_sleep
            lead = _make_lead(tmp_path, pool, name="lead_mn1s")
            out1 = await _collect_text("TAG:FO1 hello", lead, notices=failover_notices)
            failover_notices.extend(n.text for n in pool.drain_notices())
            out2 = await _collect_text("TAG:FO2 hello", lead, notices=failover_notices)
            failover_notices.extend(n.text for n in pool.drain_notices())
            assert out1 == "b-FO1"
            assert out2 == "b-FO2"
            assert pool.breaker("node_a").state() == "open"
            assert any("切換" in text or "暫停" in text for text in failover_notices)

            # Mid-turn reload advances scheduler generation while a lease is active on old generation.
            old_gen = pool.scheduler.generation
            drain_task = asyncio.create_task(_collect_text("TAG:DRAIN hold", lead))
            await held_old_gen.wait()
            new_settings = Settings(
                nodes={
                    "node_a": {
                        "base_url": srv_a.base_url,
                        "model": "topo-test-model",
                        "api_key": "local",
                        "engine": "llamacpp",
                        "max_concurrency": 1,
                    },
                    "node_b": {
                        "base_url": srv_b.base_url,
                        "model": "topo-test-model",
                        "api_key": "local",
                        "engine": "llamacpp",
                        "max_concurrency": 2,
                    },
                },
                routing={"lead": "node_b", "subagent": "node_b", "memory": "node_b"},
                fallback_order=["node_a"],
            )
            pool.reload_from_settings(new_settings)
            assert pool.scheduler.generation > old_gen
            release_old_gen.set()
            drain_out = await drain_task
            assert drain_out == "b-DRAIN"
            _assert_clean_pool(pool)
        finally:
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv_a.close()
            await srv_b.close()

    asyncio.run(_run())


def test_e2e_topology_mn_ms_fanout_barrier_partial_502_and_kv(tmp_path: Path) -> None:
    async def _run() -> None:
        async def _handler_a(_rec: _ReqRecord) -> HandlerResult:
            return (502, "bad gateway on node_a")

        async def _handler_b(rec: _ReqRecord) -> HandlerResult:
            return _text_chunks(rec, f"b-{rec.tag}")

        srv_a = _TopologyLoopbackServer(_handler_a, kv_slots=2)
        srv_b = _TopologyLoopbackServer(_handler_b, kv_slots=2)
        await srv_a.start()
        await srv_b.start()
        pool = _make_pool(
            {
                "node_a": ModelNodeConfig(
                    name="node_a",
                    base_url=srv_a.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=2,
                ),
                "node_b": ModelNodeConfig(
                    name="node_b",
                    base_url=srv_b.base_url,
                    model="topo-test-model",
                    api_key="local",
                    engine="llamacpp",
                    max_concurrency=2,
                ),
            },
            lead="node_a",
            fallback_order=["node_b"],
        )
        lead: Agent | None = None
        child1: Agent | None = None
        child2: Agent | None = None
        try:
            async def _instant_sleep(_s: float) -> None:
                await asyncio.sleep(0)

            pool.sleep = _instant_sleep
            lead = _make_lead(tmp_path, pool, name="lead_mnms")
            child1 = lead.spawn_child("sib1", max_turns=2)
            child2 = lead.spawn_child("sib2", max_turns=2)

            # Register JoinBarrier across two concurrent background subagents sharing a FanoutGroup
            # on node_b (2 slots -> max_parallel = 1), proving serialization and rigorous settlement.
            runner = BackgroundTaskRunner()
            resolved_barriers: list[tuple[JoinBarrier, str]] = []
            failover_notices: list[str] = []
            sib_in_flight = 0
            peak_sib_in_flight = 0
            key_b = srv_b.endpoint_key

            async with pool.scheduler.acquire(key_b, capacity=2, priority=Priority.P0, task_id="lead_fan") as parent:
                async with pool.scheduler.fanout_group(parent, expected_count=2) as group:
                    assert group.max_parallel == 1

                    async def _sub_work(child: Agent, tag: str) -> str:
                        nonlocal sib_in_flight, peak_sib_in_flight
                        async with group.acquire_sibling(prefix_hash="px", task_id=child.scope.name):
                            sib_in_flight += 1
                            peak_sib_in_flight = max(peak_sib_in_flight, sib_in_flight)
                            try:
                                return await _collect_text(f"TAG:{tag} go", child, notices=failover_notices)
                            finally:
                                sib_in_flight -= 1

                    t1_rec = runner.submit_nowait(
                        "sib1", lambda: _sub_work(child1, "SIB1"), owner="lead", agent_name="sib1"
                    )
                    t2_rec = runner.submit_nowait(
                        "sib2", lambda: _sub_work(child2, "SIB2"), owner="lead", agent_name="sib2"
                    )
                    barrier = runner.register_barrier(
                        "lead",
                        [t1_rec.id, t2_rec.id],
                        on_resolved=lambda b, summary: resolved_barriers.append((b, summary)),
                    )

                    await asyncio.gather(
                        runner._finished[t1_rec.id].wait(),
                        runner._finished[t2_rec.id].wait(),
                    )

            assert peak_sib_in_flight == 1
            assert barrier.resolved is True
            assert len(resolved_barriers) == 1
            assert set(barrier.settled.keys()) == {t1_rec.id, t2_rec.id}
            rec1 = runner.get(t1_rec.id)
            rec2 = runner.get(t2_rec.id)
            assert rec1 is not None and rec1.state == "completed"
            assert rec2 is not None and rec2.state == "completed"
            assert rec1.result == "b-SIB1"
            assert rec2.result == "b-SIB2"

            # Verify partial-node 502 triggered failover to node_b and opened node_a breaker.
            failover_notices.extend(n.text for n in pool.drain_notices())
            assert any("切換" in text or "暫停" in text for text in failover_notices)
            assert pool.breaker("node_a").state() == "open"

            # Multi-round Lead KV retention on healthy node_b.
            lead_out_1 = await _collect_text("TAG:KV1 first", lead)
            lead_out_2 = await _collect_text("TAG:KV2 second", lead)
            assert lead_out_1 == "b-KV1"
            assert lead_out_2 == "b-KV2"
            kv_recs = [r for r in srv_b.records if r.tag in ("KV1", "KV2")]
            assert len(kv_recs) >= 2
            assert kv_recs[-1].cached_tokens > 0
            _assert_clean_pool(pool)
        finally:
            if child1 is not None:
                child1.scope.session.close()
            if child2 is not None:
                child2.scope.session.close()
            if lead is not None:
                lead.scope.session.close()
            await pool.aclose()
            await srv_a.close()
            await srv_b.close()

    asyncio.run(_run())
