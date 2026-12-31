"""CLI runner for the 2x2 topology stability matrix across loopback and live endpoints."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

# Support both `python benchmarks/topology_stability.py` and `python -m benchmarks.topology_stability`
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.core.io import atomic_write_json, atomic_write_text  # noqa: E402
from benchmarks.core.metering_proxy import MeteringProxy, ProxyConfig, ProxySummary  # noqa: E402
from benchmarks.run_bench import _LoopbackGateServer  # noqa: E402
from penna.config.primitives import env_str  # noqa: E402
from penna.context.session import Session  # noqa: E402
from penna.model.client import OpenAIModel, RetryStatus  # noqa: E402
from penna.model.node_config import ModelNodeConfig, RoleRouting  # noqa: E402
from penna.model.pool import ModelPool  # noqa: E402
from penna.model.scheduler import Priority, SchedulerEvent  # noqa: E402
from penna.runtime.agent.agent import Agent, RuntimeServices  # noqa: E402
from penna.runtime.core.loop import query  # noqa: E402
from penna.utils import events as ev  # noqa: E402

logger = logging.getLogger(__name__)

TOPOLOGIES: tuple[str, ...] = ("1n1s", "1nms", "mn1s", "mnms")


@dataclass(frozen=True)
class NodeSpec:
    """Parsed node specification loaded from JSON config or synthesized for loopback mode."""

    name: str
    base_url: str
    model: str
    engine: str = "llamacpp"
    slots: int = 1
    tier: str = "tier1"
    role: str = ""
    api_key: str = "local"
    api_key_env: str = ""

    def resolved_api_key(self) -> str:
        if self.api_key_env:
            env_val = env_str(self.api_key_env, "")
            if not env_val:
                raise ValueError(f"Environment variable {self.api_key_env!r} is unset or empty")
            return env_val
        return self.api_key or "local"


@dataclass(frozen=True)
class TopologyResult:
    """Aggregated stability metrics for a single topology cell in the 2x2 matrix."""

    topology: str
    nodes: int
    slots_per_node: int
    turns: int
    concurrency: int
    requests: int
    errors: int
    retries: int
    failovers: int
    worker_leases_acquired: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    kv_cache_hit_pct: float
    mean_ttft_ms: float | None
    total_elapsed_ms: float
    clean_pool: bool
    ok: bool


def _validate_proxy_base_url(base_url: str, *, name: str = "") -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.path.rstrip("/") not in ("", "/v1"):
        label = f"Node {name!r}" if name else "Node"
        raise ValueError(
            f"{label} has unsupported base_url path {parsed.path!r}; "
            "MeteringProxy only supports '' or '/v1'."
        )
    return parsed


def load_node_specs(config_path: Path) -> list[NodeSpec]:
    """Load and validate JSON node specifications from `config_path`."""
    raw: object = json.loads(config_path.read_text(encoding="utf-8"))
    entries: object
    if isinstance(raw, dict):
        entries = raw.get("nodes")
    elif isinstance(raw, list):
        entries = raw
    else:
        raise ValueError(f"Config must be a JSON object with 'nodes' or a JSON list: {config_path}")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Config must define a non-empty list of nodes: {config_path}")

    specs: list[NodeSpec] = []
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            raise ValueError(f"Node entry #{idx} must be a JSON object")
        name = str(item.get("name") or f"node_{idx + 1}").strip()
        base_url = str(item.get("base_url") or "").strip()
        model = str(item.get("model") or "").strip()
        if not base_url or not model:
            raise ValueError(f"Node {name!r} requires non-empty 'base_url' and 'model'")
        _validate_proxy_base_url(base_url, name=name)
        raw_slots = item.get("slots", 1)
        if isinstance(raw_slots, bool) or not isinstance(raw_slots, int) or raw_slots <= 0:
            raise ValueError(f"Node {name!r} 'slots' must be a positive integer, got {raw_slots!r}")
        specs.append(
            NodeSpec(
                name=name,
                base_url=base_url,
                model=model,
                engine=str(item.get("engine") or "llamacpp").strip(),
                slots=raw_slots,
                tier=str(item.get("tier") or "tier1").strip(),
                role=str(item.get("role") or "").strip(),
                api_key=str(item.get("api_key") or "local").strip(),
                api_key_env=str(item.get("api_key_env") or "").strip(),
            )
        )
    return specs


def _topology_shape(topology: str) -> tuple[int, int]:
    if topology == "1n1s":
        return (1, 1)
    if topology == "1nms":
        return (1, 2)
    if topology == "mn1s":
        return (2, 1)
    if topology == "mnms":
        return (2, 2)
    raise ValueError(f"Unknown topology {topology!r}; expected one of {TOPOLOGIES}")


def _infer_topology_from_specs(specs: Sequence[NodeSpec]) -> str:
    if not specs:
        raise ValueError("Cannot infer topology from empty node specs")
    nodes_label = "1n" if len(specs) == 1 else "mn"
    max_slots = max(s.slots for s in specs)
    slots_label = "1s" if max_slots <= 1 else "ms"
    return f"{nodes_label}{slots_label}"


def _make_proxy_for_url(base_url: str, *, tag: str) -> MeteringProxy:
    parsed = _validate_proxy_base_url(base_url, name=tag)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    return MeteringProxy(
        ProxyConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            upstream_host=host,
            upstream_port=port,
            upstream_scheme=scheme,
            tag=tag,
        )
    )


def _check_pool_clean(pool: ModelPool) -> bool:
    for q in list(pool.scheduler._queues.values()):
        q._drop_done_waiters()
        if q.active_total != 0 or q.waiters:
            return False
    for model in pool.models.values():
        if isinstance(model, OpenAIModel):
            ep = model.endpoint
            if (
                ep.reserved != 0
                or ep.semaphore.active != 0
                or ep.subagent_semaphore.active != 0
                or ep.background_subagent_semaphore.active != 0
            ):
                return False
    return True


def _aggregate_summaries(summaries: Sequence[ProxySummary]) -> tuple[int, int, int, int, int, float | None]:
    requests = sum(s.requests for s in summaries)
    errors = sum(s.errors for s in summaries)
    prompt_tokens = sum(s.prompt_tokens for s in summaries)
    cached_tokens = sum(s.cached_tokens for s in summaries)
    completion_tokens = sum(s.completion_tokens for s in summaries)
    ttfts = [s.mean_ttft_ms for s in summaries if s.mean_ttft_ms is not None]
    mean_ttft = round(sum(ttfts) / len(ttfts), 3) if ttfts else None
    return (requests, errors, prompt_tokens, cached_tokens, completion_tokens, mean_ttft)


async def _drive_agent_turns(agent: Agent, prefix: str, turns: int, notices: list[str]) -> None:
    for idx in range(turns):
        async for event in query(f"{prefix} turn {idx + 1}", agent):
            if isinstance(event, ev.Notice):
                notices.append(event.text)


async def _drive_worker_turns(
    child: Agent,
    pool: ModelPool,
    prefix: str,
    turns: int,
    notices: list[str],
) -> None:
    key, cap, iso = pool.scheduler_target_for(child.scope.model)
    if key:
        async with pool.scheduler.acquire(
            key,
            capacity=cap,
            kv_isolated=iso,
            priority=Priority.P2,
            task_id=child.scope.name,
        ):
            await _drive_agent_turns(child, prefix, turns, notices)
    else:
        await _drive_agent_turns(child, prefix, turns, notices)


async def _run_single_topology(
    topology: str,
    specs: Sequence[NodeSpec],
    *,
    turns: int,
    concurrency: int,
) -> TopologyResult:
    if not specs:
        raise ValueError("Cannot run topology with empty node specs")
    t0 = time.perf_counter()
    proxies: list[MeteringProxy] = []
    node_configs: dict[str, ModelNodeConfig] = {}
    lead_name = specs[0].name
    sub_name = specs[-1].name

    try:
        for spec in specs:
            proxy = _make_proxy_for_url(spec.base_url, tag=f"{topology}:{spec.name}")
            proxy.start()
            proxies.append(proxy)
            if spec.role == "lead":
                lead_name = spec.name
            elif spec.role == "subagent":
                sub_name = spec.name
            node_configs[spec.name] = ModelNodeConfig(
                name=spec.name,
                base_url=proxy.base_url,
                model=spec.model,
                api_key=spec.resolved_api_key(),
                engine=spec.engine,
                max_concurrency=spec.slots,
                tier=spec.tier,
            )

        retry_count = 0
        failover_count = 0
        sched_events: list[SchedulerEvent] = []

        def _on_retry(_status: RetryStatus) -> None:
            nonlocal retry_count
            retry_count += 1

        fallback_order = [s.name for s in specs if s.name != lead_name]
        pool = ModelPool(
            node_configs,
            routing=RoleRouting(lead=lead_name, subagent=sub_name, memory=lead_name),
            fallback_order=fallback_order,
            on_retry=_on_retry,
        )
        pool.scheduler.add_listener(sched_events.append)
        for spec in specs:
            m = pool.models.get(spec.name)
            if isinstance(m, OpenAIModel):
                m.endpoint.detected_dialect = spec.engine

        lead: Agent | None = None
        children: list[Agent] = []
        with tempfile.TemporaryDirectory(prefix=f"penna-topo-{topology}-") as td:
            workdir = Path(td)
            try:
                services = RuntimeServices.minimal(workdir, model_pool=pool)
                lead = Agent.create(
                    workdir,
                    pool.for_role("lead"),
                    Session(workdir / f"lead_{topology}.jsonl"),
                    services=services,
                )
                eff_conc = max(1, concurrency)
                total_slots = sum(max(1, s.slots) for s in specs)
                worker_count = min(eff_conc - 1, max(1, total_slots)) if eff_conc > 1 else 0
                for i in range(worker_count):
                    children.append(lead.spawn_child(f"{topology}_bg_{i + 1}", max_turns=max(1, turns)))

                notices: list[str] = []
                tasks: list[asyncio.Task[None]] = [
                    asyncio.create_task(_drive_agent_turns(lead, f"[{topology}:lead]", max(1, turns), notices))
                ]
                for i, child in enumerate(children):
                    tasks.append(
                        asyncio.create_task(
                            _drive_worker_turns(child, pool, f"[{topology}:bg{i + 1}]", max(1, turns), notices)
                        )
                    )
                await asyncio.gather(*tasks)

                # Count failovers strictly from Penna's own pool/stream notices (never MeteringProxy).
                notices.extend(
                    notice.text for notice in pool.drain_notices() if isinstance(notice, ev.Notice)
                )
                failover_count = sum(1 for text in notices if "切換" in text)

                clean_pool = _check_pool_clean(pool)
            finally:
                for child in children:
                    try:
                        child.scope.session.close()
                    except (OSError, RuntimeError) as exc:
                        logger.warning("Failed to close child session %s: %s", child.scope.name, exc)
                if lead is not None:
                    try:
                        lead.scope.session.close()
                    except (OSError, RuntimeError) as exc:
                        logger.warning("Failed to close lead session %s: %s", lead.scope.name, exc)
                await pool.aclose()

        summaries = [p.summary() for p in proxies]
        requests, errors, prompt_tokens, cached_tokens, completion_tokens, mean_ttft = (
            _aggregate_summaries(summaries)
        )
        total_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        kv_hit_pct = round((cached_tokens / prompt_tokens) * 100.0, 2) if prompt_tokens > 0 else 0.0
        worker_leases_acquired = sum(
            1 for e in sched_events if e.kind == "queue_acquired" and e.priority == Priority.P2.label
        )
        return TopologyResult(
            topology=topology,
            nodes=len(specs),
            slots_per_node=max(s.slots for s in specs),
            turns=max(1, turns),
            concurrency=max(1, concurrency),
            requests=requests,
            errors=errors,
            retries=retry_count,
            failovers=failover_count,
            worker_leases_acquired=worker_leases_acquired,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            kv_cache_hit_pct=kv_hit_pct,
            mean_ttft_ms=mean_ttft,
            total_elapsed_ms=total_elapsed_ms,
            clean_pool=clean_pool,
            ok=(requests > 0 and errors == 0 and clean_pool),
        )
    finally:
        for proxy in proxies:
            try:
                proxy.stop()
            except (OSError, RuntimeError) as exc:
                logger.warning("Failed to stop metering proxy: %s", exc)


def _run_topology_loopback(topology: str, *, turns: int, concurrency: int) -> TopologyResult:
    nodes_count, slots_per_node = _topology_shape(topology)
    servers: list[_LoopbackGateServer] = []
    try:
        specs: list[NodeSpec] = []
        for idx in range(nodes_count):
            srv = _LoopbackGateServer(model=f"loopback-{topology}-{idx + 1}", kv_slots=slots_per_node)
            srv.__enter__()
            servers.append(srv)
            specs.append(
                NodeSpec(
                    name=f"node_{idx + 1}",
                    base_url=srv.base_url,
                    model=srv.model,
                    engine="llamacpp",
                    slots=slots_per_node,
                    tier="tier1",
                    role="lead" if idx == 0 else "subagent",
                    api_key="local",
                )
            )
        return asyncio.run(
            _run_single_topology(topology, specs, turns=turns, concurrency=concurrency)
        )
    finally:
        for srv in servers:
            try:
                srv.__exit__(None, None, None)
            except (OSError, RuntimeError) as exc:
                logger.warning("Failed to stop loopback server: %s", exc)


def _render_markdown(results: Sequence[TopologyResult], *, loopback: bool, generated_at: str) -> str:
    lines = [
        "# 2x2 Topology Stability Matrix",
        "",
        f"- Generated: `{generated_at}`",
        f"- Mode: `{'loopback' if loopback else 'live'}`",
        "",
        "| Topology | Nodes | Slots/Node | Requests | Errors | Retries | Failovers | P2 Leases | KV Hit % | Mean TTFT (ms) | Elapsed (ms) | Clean Pool | Status |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |",
    ]
    for r in results:
        ttft = f"{r.mean_ttft_ms:.2f}" if r.mean_ttft_ms is not None else "n/a"
        lines.append(
            f"| `{r.topology}` | {r.nodes} | {r.slots_per_node} | {r.requests} | {r.errors} "
            f"| {r.retries} | {r.failovers} | {r.worker_leases_acquired} | {r.kv_cache_hit_pct:.2f}% | {ttft} "
            f"| {r.total_elapsed_ms:.2f} | {'yes' if r.clean_pool else 'no'} | {'PASS' if r.ok else 'FAIL'} |"
        )
    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Penna 2x2 topology stability matrix.")
    parser.add_argument(
        "--topology",
        choices=(*TOPOLOGIES, "all"),
        default="all",
        help="Topology cell to run (default: all).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to JSON node config file (required unless --loopback is set).",
    )
    parser.add_argument("--turns", type=int, default=2, help="Turns per agent (default: 2).")
    parser.add_argument("--concurrency", type=int, default=2, help="Concurrent agent count (default: 2).")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(".scratch/topology-stability"),
        help="Output directory for stability_matrix.json and stability_matrix.md.",
    )
    parser.add_argument(
        "--loopback",
        action="store_true",
        help="Use offline in-process _LoopbackGateServer instances instead of live endpoints.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not args.loopback and args.config is None:
        parser.error("Either --loopback or --config PATH is required.")

    results: list[TopologyResult] = []
    if args.loopback:
        selected: tuple[str, ...] = TOPOLOGIES if args.topology == "all" else (str(args.topology),)
        for topo in selected:
            results.append(_run_topology_loopback(topo, turns=int(args.turns), concurrency=int(args.concurrency)))
    else:
        specs = load_node_specs(Path(args.config))
        inferred = _infer_topology_from_specs(specs)
        if args.topology != "all" and str(args.topology) != inferred:
            parser.error(
                f"Live config topology mismatch: config implies {inferred!r} "
                f"(nodes={len(specs)}, max_slots={max(s.slots for s in specs)}), "
                f"but --topology {args.topology!r} was requested."
            )
        results.append(
            asyncio.run(
                _run_single_topology(inferred, specs, turns=int(args.turns), concurrency=int(args.concurrency))
            )
        )

    generated_at = datetime.now(timezone.utc).isoformat()
    payload: dict[str, object] = {
        "schema": 1,
        "generated_at": generated_at,
        "loopback": bool(args.loopback),
        "results": [asdict(r) for r in results],
    }
    out_dir = Path(args.output_dir)
    atomic_write_json(out_dir / "stability_matrix.json", payload)
    atomic_write_text(out_dir / "stability_matrix.md", _render_markdown(results, loopback=bool(args.loopback), generated_at=generated_at))

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
