"""Backwards-compatible Docker-to-host HTTP/SSE proxy CLI delegating to MeteringProxy.

Forwards requests from Harbor Docker containers (for example via
`http://host.docker.internal:18080/v1`) to a local model server while rewriting
the Host header, enforcing pinned sampling parameters, streaming SSE chunks
incrementally, and optionally logging metered calls to JSONL.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path

HARBOR_ROOT = Path(__file__).resolve().parent
BENCH_ROOT = HARBOR_ROOT.parent
REPO_ROOT = BENCH_ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.core.metering_proxy import MeteringProxy, ProxyConfig  # noqa: E402

__all__ = [
    "build_proxy_config",
    "main",
]


def _parse_sampling_json(raw: str) -> dict[str, object] | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid --enforce-sampling-json payload: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--enforce-sampling-json must decode to a JSON object")
    return {str(k): v for k, v in parsed.items()}


def build_proxy_config(argv: Sequence[str] | None = None) -> ProxyConfig:
    """Parse host_proxy CLI arguments and return an immutable ProxyConfig."""
    parser = argparse.ArgumentParser(
        description="Docker host proxy for local model endpoint (backed by MeteringProxy)"
    )
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=18080)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, default=8080)
    parser.add_argument(
        "--enforce-sampling-json",
        default="",
        help="Optional JSON object of sampling parameters to enforce on chat/responses/messages POST bodies.",
    )
    parser.add_argument(
        "--log-jsonl",
        default="",
        help="Optional JSONL file path for metered per-request proxy logs.",
    )
    parser.add_argument(
        "--tag",
        default="",
        help="Optional tag attached to every metered proxy log record.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    enforce_sampling = _parse_sampling_json(str(args.enforce_sampling_json))
    log_path = Path(str(args.log_jsonl)) if str(args.log_jsonl).strip() else None

    return ProxyConfig(
        listen_host=str(args.listen_host),
        listen_port=int(args.listen_port),
        upstream_host=str(args.upstream_host),
        upstream_port=int(args.upstream_port),
        upstream_scheme="http",
        enforce_sampling=enforce_sampling,
        log_jsonl_path=log_path,
        tag=str(args.tag),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Start the MeteringProxy server and serve until interrupted."""
    try:
        cfg = build_proxy_config(argv)
    except ValueError as exc:
        print(f"[host_proxy] Error: {exc}", file=sys.stderr, flush=True)
        return 2

    proxy = MeteringProxy(cfg)
    listen_url = proxy.start()
    print(
        f"[host_proxy] listening on {listen_url} -> "
        f"{cfg.upstream_scheme}://{cfg.upstream_host}:{cfg.upstream_port}",
        flush=True,
    )
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        proxy.stop()


if __name__ == "__main__":
    sys.exit(main())
