"""Cross-platform Harbor benchmark launcher, fairness orchestrator, and result bundler for Penna.

Generates a runtime Harbor YAML config from CLI flags, manages the MeteringProxy
host bridge, builds the Penna wheel, runs Harbor (optionally via ephemeral `uvx`),
packs/unpacks v2 portable bundles via `benchmarks.core.io`, and exports unified
scorecard JSON via `benchmarks.adapters.harbor_import`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

HARBOR_ROOT = Path(__file__).resolve().parent
BENCH_ROOT = HARBOR_ROOT.parent
REPO_ROOT = BENCH_ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.adapters.harbor_import import import_harbor_job  # noqa: E402
from benchmarks.adapters.peer_cli import build_harbor_agent_entry  # noqa: E402
from benchmarks.bench_config import load_effective_config  # noqa: E402
from benchmarks.core.ephemeral_env import build_uvx_cmd  # noqa: E402
from benchmarks.core.io import atomic_write_json, pack_bundle, unpack_bundle  # noqa: E402

JOBS_DIR = HARBOR_ROOT / "jobs"
DIST_DIR = REPO_ROOT / "dist"
HOST_PROXY_SCRIPT = HARBOR_ROOT / "host_proxy.py"
WIN_DOCKER_BIN = Path(r"C:\Program Files\Docker\Docker\resources\bin")

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
PEER_ARENA_AGENTS: tuple[str, ...] = ("penna", "mini-swe-agent", "terminus-2")
PEER_ARENA_EXTENDED_AGENTS: tuple[str, ...] = ("penna", "opencode", "mini-swe-agent", "terminus-2")

HARBOR_PRESETS: dict[str, str] = {
    "terminal-bench-4.1": "terminal-bench@4.1",
    "terminal-bench-2": "terminal-bench@2.0",
    "terminal-bench-science": "terminal-bench-science@0.1",
    "swebench-pro": "swebench-pro",
    "swebench-live": "swebench-live",
    "swebench-lite": "swebench-lite",
    "swebench-verified": "swebench-verified",
    "aider-polyglot": "aider-polyglot",
    "tau2-bench": "tau2-bench",
}
LEGACY_HARBOR_PRESETS: frozenset[str] = frozenset({"swebench-verified"})

HARBOR_PROFILE_TASKS: dict[str, int | None] = {
    "smoke": 3,
    "quick": 15,
    "full": None,
}

# Baseline container resources scaled by resource_headroom into Harbor's real
# environment.override_cpus / environment.override_memory_mb fields.
BASE_CONTAINER_CPUS = 2
BASE_CONTAINER_MEMORY_MB = 4096


def compute_resource_overrides(resource_headroom: float) -> tuple[int, int] | None:
    """Map resource_headroom (> 1.0) to Harbor (override_cpus, override_memory_mb)."""
    if not math.isfinite(resource_headroom) or resource_headroom < 1.0:
        raise ValueError(
            f"resource_headroom must be finite and >= 1.0 (got {resource_headroom!r})"
        )
    if resource_headroom <= 1.0:
        return None
    cpus = max(1, round(BASE_CONTAINER_CPUS * resource_headroom))
    memory_mb = max(1, round(BASE_CONTAINER_MEMORY_MB * resource_headroom))
    return cpus, memory_mb


@dataclass(frozen=True)
class EndpointPlan:
    """Resolved host and container endpoint routing plan."""

    host_base_url: str
    container_base_url: str
    use_proxy: bool
    proxy_port: int
    upstream_host: str
    upstream_port: int
    extra_hosts: tuple[str, ...] = ()
    linux_bridge_ip: str = ""


@dataclass(frozen=True)
class HarborRunConfig:
    """Complete runtime parameters rendered into a Harbor YAML config."""

    stage: int
    job_name: str
    jobs_dir: str
    dataset_name: str
    dataset_version: str
    n_tasks: int | None
    agents: tuple[str, ...]
    harbor_model: str
    endpoint: EndpointPlan
    api_key: str
    concurrency: int
    n_attempts: int = 1
    sampling_params: dict[str, object] = field(default_factory=dict)
    disable_web: bool = True
    metering_log: str = ""
    wheelhouse_dir: str = ""
    resource_headroom: float = 3.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.resource_headroom) or self.resource_headroom < 1.0:
            raise ValueError(
                f"resource_headroom must be finite and >= 1.0 (got {self.resource_headroom!r})"
            )


def normalize_harbor_model(model: str) -> str:
    """Ensure model_name carries a provider prefix (defaults to openai/)."""
    cleaned = model.strip()
    if not cleaned:
        raise ValueError("--model must not be empty")
    if "/" in cleaned:
        return cleaned
    return f"openai/{cleaned}"


def parse_dataset_spec(dataset: str) -> tuple[str, str]:
    """Parse a Harbor dataset specifier like 'terminal-bench@2.0'."""
    cleaned = dataset.strip()
    if not cleaned:
        raise ValueError("--dataset must not be empty")
    if "@" in cleaned:
        name, version = cleaned.split("@", 1)
        name = name.strip()
        version = version.strip()
        if not name:
            raise ValueError(f"Invalid --dataset specifier: {dataset!r}")
        return name, version
    return cleaned, ""


def legacy_preset_warning(preset: str) -> str | None:
    """Return a deprecation warning string if `preset` is in LEGACY_HARBOR_PRESETS."""
    cleaned = preset.strip().lower()
    if cleaned in LEGACY_HARBOR_PRESETS:
        return (
            f"[harbor] Deprecation notice: preset {cleaned!r} is marked legacy due to known "
            "contamination and saturation concerns; prefer 'swebench-pro' or 'swebench-live' "
            "for modern evaluations. Continuing without failing."
        )
    return None


def detect_linux_docker_bridge_ip(*, platform_name: str | None = None) -> str | None:
    """Best-effort detection of the Linux Docker default bridge gateway IP."""
    plat = platform_name if platform_name is not None else sys.platform
    if not plat.startswith("linux"):
        return None
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return None
    try:
        proc = subprocess.run(
            [
                docker_bin,
                "network",
                "inspect",
                "bridge",
                "--format",
                "{{(index .IPAM.Config 0).Gateway}}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    candidate = proc.stdout.strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", candidate):
        return candidate
    return None


def resolve_endpoint_plan(
    base_url: str,
    *,
    proxy_port: int,
    no_proxy: bool,
    platform_name: str | None = None,
) -> EndpointPlan:
    """Decide whether Docker containers reach the model via host_proxy or directly."""
    cleaned = base_url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid --base-url: {base_url!r} (expected http(s)://host[:port]/path)")
    if not (1 <= proxy_port <= 65535):
        raise ValueError(f"--proxy-port must be between 1 and 65535 (got {proxy_port})")

    host = parsed.hostname.lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or ""
    use_proxy = (host in _LOCAL_HOSTS) and (not no_proxy) and (parsed.scheme == "http")
    plat = platform_name if platform_name is not None else sys.platform

    if use_proxy:
        upstream_host = "127.0.0.1" if host == "0.0.0.0" else parsed.hostname
        extra_hosts: tuple[str, ...] = ()
        bridge_ip = ""
        if plat.startswith("linux"):
            extra_hosts = ("host.docker.internal:host-gateway",)
            detected = detect_linux_docker_bridge_ip(platform_name=plat)
            if detected:
                bridge_ip = detected
        container_url = f"http://host.docker.internal:{proxy_port}{path}"
        return EndpointPlan(
            host_base_url=cleaned,
            container_base_url=container_url,
            use_proxy=True,
            proxy_port=proxy_port,
            upstream_host=upstream_host,
            upstream_port=port,
            extra_hosts=extra_hosts,
            linux_bridge_ip=bridge_ip,
        )

    return EndpointPlan(
        host_base_url=cleaned,
        container_base_url=cleaned,
        use_proxy=False,
        proxy_port=proxy_port,
        upstream_host=parsed.hostname,
        upstream_port=port,
    )


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "run"


def _default_job_name(
    stage: int,
    dataset_name: str,
    dataset_version: str,
    agents: tuple[str, ...],
) -> str:
    agents_slug = "-vs-".join(_slugify(a) for a in agents)
    ds_slug = _slugify(f"{dataset_name}-{dataset_version}" if dataset_version else dataset_name)
    return f"{agents_slug}-{ds_slug}-stage{stage}"


def _yaml_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _append_yaml_mapping(
    lines: list[str],
    mapping: Mapping[str, object],
    *,
    indent: int,
) -> None:
    pad = " " * indent
    for key, val in mapping.items():
        if isinstance(val, Mapping):
            lines.append(f"{pad}{key}:")
            _append_yaml_mapping(lines, {str(k): v for k, v in val.items()}, indent=indent + 2)
        elif isinstance(val, (list, tuple)):
            lines.append(f"{pad}{key}:")
            for item in val:
                lines.append(f"{pad}  - {_yaml_scalar(item)}")
        else:
            lines.append(f"{pad}{key}: {_yaml_scalar(val)}")


def render_harbor_yaml(cfg: HarborRunConfig) -> str:
    """Render a Harbor YAML configuration file using only Python stdlib."""
    lines: list[str] = []
    if cfg.metering_log:
        lines.append(f"# metering_log: {_yaml_scalar(cfg.metering_log)}")
    if cfg.endpoint.extra_hosts:
        lines.append(f"# linux_extra_hosts: {', '.join(cfg.endpoint.extra_hosts)}")
    if cfg.endpoint.linux_bridge_ip:
        lines.append(f"# linux_docker_bridge_ip: {cfg.endpoint.linux_bridge_ip}")

    resource_overrides = compute_resource_overrides(cfg.resource_headroom)
    if resource_overrides is not None:
        override_cpus, override_memory_mb = resource_overrides
        lines.append(
            f"# resource_headroom: {cfg.resource_headroom} -> "
            f"override_cpus={override_cpus}, override_memory_mb={override_memory_mb} "
            f"(baseline {BASE_CONTAINER_CPUS} CPUs / {BASE_CONTAINER_MEMORY_MB} MB)"
        )

    lines.extend(
        [
            f"job_name: {_yaml_scalar(cfg.job_name)}",
            f"jobs_dir: {_yaml_scalar(cfg.jobs_dir)}",
            f"n_attempts: {cfg.n_attempts}",
            "orchestrator:",
            "  type: local",
            f"  n_concurrent_trials: {cfg.concurrency}",
            "",
            "environment:",
            "  type: docker",
            "  force_build: false",
            "  delete: true",
        ]
    )
    if resource_overrides is not None:
        override_cpus, override_memory_mb = resource_overrides
        lines.append(f"  override_cpus: {override_cpus}")
        lines.append(f"  override_memory_mb: {override_memory_mb}")
    lines.extend(
        [
            "",
            "datasets:",
            f"  - name: {_yaml_scalar(cfg.dataset_name)}",
        ]
    )
    if cfg.dataset_version:
        lines.append(f"    version: {_yaml_scalar(cfg.dataset_version)}")
    if cfg.n_tasks is not None and cfg.n_tasks > 0:
        lines.append(f"    n_tasks: {cfg.n_tasks}")

    lines.append("")
    lines.append("agents:")
    for agent in cfg.agents:
        extra_kwargs: dict[str, object] = {}
        if agent == "penna":
            extra_kwargs["disable_web"] = cfg.disable_web
            extra_kwargs["enable_trace"] = True
            if cfg.sampling_params:
                extra_kwargs["sampling_params"] = dict(cfg.sampling_params)
            if cfg.wheelhouse_dir:
                extra_kwargs["wheelhouse_dir"] = cfg.wheelhouse_dir

        try:
            entry = build_harbor_agent_entry(
                agent,
                model=cfg.harbor_model,
                base_url=cfg.endpoint.container_base_url,
                api_key=cfg.api_key,
                extra_kwargs=extra_kwargs or None,
            )
        except ValueError:
            entry = {
                "name": agent,
                "model_name": cfg.harbor_model,
                "kwargs": {"api_base": cfg.endpoint.container_base_url},
            }

        if "import_path" in entry:
            lines.append(f"  - import_path: {_yaml_scalar(entry['import_path'])}")
        else:
            lines.append(f"  - name: {_yaml_scalar(entry['name'])}")
        lines.append(f"    model_name: {_yaml_scalar(entry['model_name'])}")
        raw_kwargs = entry.get("kwargs")
        if isinstance(raw_kwargs, Mapping) and raw_kwargs:
            lines.append("    kwargs:")
            _append_yaml_mapping(
                lines,
                {str(k): v for k, v in raw_kwargs.items()},
                indent=6,
            )

    return "\n".join(lines) + "\n"


def pack_job_dir(job_dir: Path, bundle_out: Path | None = None) -> Path:
    """Pack a Harbor job directory into a SHA-256-verified unified v2 .tar.gz bundle."""
    return pack_bundle(job_dir, output_path=bundle_out, kind="harbor")


def unpack_job_bundle(bundle_path: Path, dest_root: Path = JOBS_DIR) -> Path:
    """Safely extract a v2 or legacy v1 Harbor job bundle and verify all SHA-256 digests."""
    return unpack_bundle(bundle_path, dest_root=dest_root, verify_checksums=True)


def export_scorecard_dir(
    job_dir: Path,
    out_dir: Path,
    *,
    proxy_log_path: Path | None = None,
    model_override: str = "",
) -> tuple[Path, Path, int]:
    """Import a Harbor job directory and write unified run_meta.json + results.json."""
    imported = import_harbor_job(
        job_dir,
        proxy_log_path=proxy_log_path,
        model_override=model_override,
    )
    resolved_out = out_dir.resolve()
    resolved_out.mkdir(parents=True, exist_ok=True)
    meta_path = resolved_out / "run_meta.json"
    results_path = resolved_out / "results.json"
    atomic_write_json(meta_path, imported.run_meta)
    atomic_write_json(results_path, imported.records)
    return meta_path, results_path, imported.trials_imported


def _runtime_env(cfg: HarborRunConfig) -> dict[str, str]:
    env = dict(os.environ)
    if sys.platform == "win32" and WIN_DOCKER_BIN.is_dir():
        win_bin = str(WIN_DOCKER_BIN)
        current_path = env.get("PATH", "")
        if win_bin.lower() not in current_path.lower():
            env["PATH"] = f"{win_bin}{os.pathsep}{current_path}"

    repo_str = str(REPO_ROOT)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_py}" if existing_py else repo_str
    env["OPENAI_API_KEY"] = cfg.api_key
    env["OPENAI_BASE_URL"] = cfg.endpoint.container_base_url
    return env


def _find_harbor_cli(env: Mapping[str, str]) -> str | None:
    found = shutil.which("harbor", path=env.get("PATH"))
    if found:
        return found
    local_bin = (
        Path.home()
        / ".local"
        / "bin"
        / ("harbor.exe" if sys.platform == "win32" else "harbor")
    )
    if local_bin.is_file():
        return str(local_bin)
    return None


def build_harbor_invocation(
    harbor_args: Sequence[str],
    *,
    env: Mapping[str, str],
    ephemeral: bool,
) -> list[str]:
    """Resolve the command prefix for running Harbor (global CLI or ephemeral `uvx`)."""
    if ephemeral:
        return build_uvx_cmd("harbor", harbor_args, from_spec="harbor")
    harbor_bin = _find_harbor_cli(env)
    if harbor_bin:
        return [harbor_bin, *(str(a) for a in harbor_args)]
    return build_uvx_cmd("harbor", harbor_args, from_spec="harbor")


def _ensure_docker(env: dict[str, str]) -> None:
    docker_bin = shutil.which("docker", path=env.get("PATH"))
    if not docker_bin:
        raise RuntimeError(
            "Docker CLI not found on PATH. Install Docker Desktop (Windows/macOS) or Docker Engine (Linux) "
            "and ensure the daemon is running."
        )
    proc = subprocess.run(
        [docker_bin, "info", "--format", "{{.ServerVersion}}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Docker daemon is not reachable: {detail}")
    print(f"[harbor] Docker Engine {proc.stdout.strip()} ready", flush=True)


def _ensure_harbor_cmd(env: dict[str, str], *, ephemeral: bool) -> list[str]:
    if ephemeral:
        if not shutil.which("uvx", path=env.get("PATH")) and not shutil.which("uv", path=env.get("PATH")):
            raise RuntimeError("--ephemeral-harbor requires `uvx` / `uv` on PATH.")
        return build_uvx_cmd("harbor", [], from_spec="harbor")

    harbor_bin = _find_harbor_cli(env)
    if harbor_bin:
        return [harbor_bin]

    if shutil.which("uvx", path=env.get("PATH")):
        print(
            "[harbor] harbor CLI not globally installed; running ephemerally via `uvx --from harbor harbor`",
            flush=True,
        )
        return build_uvx_cmd("harbor", [], from_spec="harbor")

    uv_bin = shutil.which("uv", path=env.get("PATH"))
    if not uv_bin:
        raise RuntimeError(
            "harbor CLI not found and uv is unavailable. Install harbor via `uv tool install harbor`."
        )
    print("[harbor] harbor CLI not found; installing via `uv tool install harbor` ...", flush=True)
    proc = subprocess.run([uv_bin, "tool", "install", "harbor"], env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError("Failed to install harbor CLI via `uv tool install harbor`.")
    harbor_bin = _find_harbor_cli(env)
    if not harbor_bin:
        raise RuntimeError(
            "harbor CLI was installed, but is not on PATH. Add ~/.local/bin to PATH and retry."
        )
    return [harbor_bin]


def _ensure_penna_wheel(env: dict[str, str], *, skip_build: bool) -> Path:
    if not skip_build:
        uv_bin = shutil.which("uv", path=env.get("PATH"))
        if not uv_bin:
            raise RuntimeError(
                "uv not found on PATH; cannot build dist/penna-*.whl. "
                "Install uv or build the wheel manually and pass --skip-wheel-build."
            )
        print("[harbor] building fresh Penna wheel via `uv build --wheel` ...", flush=True)
        proc = subprocess.run([uv_bin, "build", "--wheel"], cwd=REPO_ROOT, env=env, check=False)
        if proc.returncode != 0:
            raise RuntimeError("`uv build --wheel` failed.")

    wheels = (
        sorted(DIST_DIR.glob("penna-*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if DIST_DIR.is_dir()
        else []
    )
    if not wheels:
        raise FileNotFoundError(
            f"No dist/penna-*.whl found in {DIST_DIR}. Run without --skip-wheel-build."
        )
    print(f"[harbor] wheel ready: {wheels[0]}", flush=True)
    return wheels[0]


def _start_host_proxy(cfg: HarborRunConfig, env: dict[str, str]) -> subprocess.Popen[bytes]:
    endpoint = cfg.endpoint
    cmd = [
        sys.executable,
        str(HOST_PROXY_SCRIPT),
        "--listen-host",
        "0.0.0.0",
        "--listen-port",
        str(endpoint.proxy_port),
        "--upstream-host",
        endpoint.upstream_host,
        "--upstream-port",
        str(endpoint.upstream_port),
        "--tag",
        cfg.job_name,
    ]
    if cfg.sampling_params:
        cmd.extend(["--enforce-sampling-json", json.dumps(cfg.sampling_params, ensure_ascii=False)])
    if cfg.metering_log:
        cmd.extend(["--log-jsonl", cfg.metering_log])

    print(
        f"[harbor] starting MeteringProxy host bridge: 0.0.0.0:{endpoint.proxy_port} -> "
        f"{endpoint.upstream_host}:{endpoint.upstream_port}",
        flush=True,
    )
    proc = subprocess.Popen(cmd, cwd=REPO_ROOT, env=env)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"host_proxy.py exited prematurely with code {proc.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", endpoint.proxy_port), timeout=0.5):
                return proc
        except OSError:
            time.sleep(0.1)

    proc.terminate()
    raise RuntimeError(f"Timed out waiting for host_proxy.py on port {endpoint.proxy_port}")


def _stop_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _extract_sampling_params(args: argparse.Namespace) -> dict[str, object]:
    params: dict[str, object] = {}
    raw_json = str(getattr(args, "sampling_json", "") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except ValueError as exc:
            raise ValueError(f"Invalid --sampling-json payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--sampling-json must decode to a JSON object")
        for key, val in parsed.items():
            if val is not None:
                params[str(key)] = val

    for attr, key in (
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("max_tokens", "max_tokens"),
        ("seed", "seed"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            params[key] = val
    return params


def build_run_config(args: argparse.Namespace) -> HarborRunConfig:
    """Validate CLI arguments and construct an immutable HarborRunConfig."""
    if args.concurrency < 1:
        raise ValueError(f"--concurrency must be >= 1 (got {args.concurrency})")

    n_attempts = int(getattr(args, "trials", 1) or 1)
    if n_attempts < 1:
        raise ValueError(f"--trials must be >= 1 (got {n_attempts})")

    preset = str(getattr(args, "preset", "") or "").strip().lower()
    deprecation = legacy_preset_warning(preset)
    if deprecation:
        print(deprecation, file=sys.stderr, flush=True)

    raw_dataset = HARBOR_PRESETS[preset] if preset in HARBOR_PRESETS else args.dataset
    dataset_name, dataset_version = parse_dataset_spec(raw_dataset)
    harbor_model = normalize_harbor_model(args.model)
    endpoint = resolve_endpoint_plan(
        args.base_url,
        proxy_port=args.proxy_port,
        no_proxy=args.no_proxy,
    )

    if args.agents:
        agents = tuple(a.strip() for a in args.agents.split(",") if a.strip())
        if not agents:
            raise ValueError("--agents must name at least one agent")
    elif bool(getattr(args, "peer_arena_extended", False)):
        agents = PEER_ARENA_EXTENDED_AGENTS
    elif bool(getattr(args, "peer_arena", False)):
        agents = PEER_ARENA_AGENTS
    else:
        agents = (
            ("penna", "terminus-2")
            if args.stage == 1 and not preset.startswith("swebench")
            else ("penna",)
        )

    profile = str(getattr(args, "profile", "") or "").strip().lower()
    if args.n_tasks is not None:
        if args.n_tasks < 0:
            raise ValueError("--n-tasks must be >= 0 (0 means all tasks)")
        n_tasks: int | None = args.n_tasks if args.n_tasks > 0 else None
    elif profile in HARBOR_PROFILE_TASKS:
        n_tasks = HARBOR_PROFILE_TASKS[profile]
    else:
        n_tasks = 15 if args.stage == 1 else None

    job_name = (
        args.job_name.strip()
        if args.job_name
        else _default_job_name(args.stage, dataset_name, dataset_version, agents)
    )

    sampling_params = _extract_sampling_params(args)
    disable_web = not bool(getattr(args, "allow_web", False))
    metering_log = str(getattr(args, "metering_log", "") or "").strip()
    wheelhouse_dir = str(getattr(args, "wheelhouse_dir", "") or "").strip()
    raw_headroom = getattr(args, "resource_headroom", 3.0)
    resource_headroom = 3.0 if raw_headroom is None else float(raw_headroom)
    if not math.isfinite(resource_headroom) or resource_headroom < 1.0:
        raise ValueError(f"--resource-headroom must be finite and >= 1.0 (got {resource_headroom!r})")

    return HarborRunConfig(
        stage=args.stage,
        job_name=job_name,
        jobs_dir="benchmarks/harbor/jobs",
        dataset_name=dataset_name,
        dataset_version=dataset_version,
        n_tasks=n_tasks,
        agents=agents,
        harbor_model=harbor_model,
        endpoint=endpoint,
        api_key=args.api_key,
        concurrency=args.concurrency,
        n_attempts=n_attempts,
        sampling_params=sampling_params,
        disable_web=disable_web,
        metering_log=metering_log,
        wheelhouse_dir=wheelhouse_dir,
        resource_headroom=resource_headroom,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cross-platform Harbor benchmark launcher and job bundler for Penna.",
    )
    parser.add_argument(
        "--stage",
        type=int,
        choices=(1, 2),
        default=1,
        help="Stage 1: 15-task Penna vs Terminus-2; Stage 2: full Terminal-Bench Penna run (default: 1).",
    )
    parser.add_argument(
        "--agents",
        default="",
        help="Comma-separated agent list override (default: penna,terminus-2 for Stage 1; penna for Stage 2).",
    )
    parser.add_argument(
        "--peer-arena",
        action="store_true",
        help="Run the standard peer arena (penna, mini-swe-agent, terminus-2) when --agents is not given.",
    )
    parser.add_argument(
        "--peer-arena-extended",
        action="store_true",
        help=(
            "Run the extended peer arena (penna, opencode, mini-swe-agent, terminus-2) "
            "when --agents is not given."
        ),
    )
    parser.add_argument(
        "--resource-headroom",
        type=float,
        default=3.0,
        help=(
            "Container CPU/memory headroom multiplier (>= 1.0, default: 3.0) to suppress "
            "infrastructure noise per Anthropic's Terminal-Bench study."
        ),
    )
    parser.add_argument(
        "--preset",
        choices=tuple(sorted(HARBOR_PRESETS)),
        default="",
        help=(
            "Named Docker benchmark preset: "
            + ", ".join(sorted(HARBOR_PRESETS))
            + "."
        ),
    )
    parser.add_argument(
        "--profile",
        choices=("smoke", "quick", "full"),
        default="",
        help="Resource-tiered Docker slice: smoke (3 tasks, ~3-5 GB), quick (15 tasks), or full (all tasks).",
    )
    parser.add_argument(
        "--dataset",
        default="terminal-bench@2.0",
        help="Harbor dataset specifier in name@version format (default: terminal-bench@2.0).",
    )
    parser.add_argument(
        "--n-tasks",
        type=int,
        default=None,
        help="Override task count (default: 15 for Stage 1, all tasks for Stage 2; pass 0 for all tasks).",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=1,
        help="Number of attempts/trials per task (maps to Harbor n_attempts; default: 1).",
    )
    parser.add_argument(
        "--config",
        default="",
        help="Path to local benchmark config JSON (default: BENCH_CONFIG or benchmarks/bench.local.json).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Host model server base URL (overrides saved config / BENCH_BASE_URL).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID (overrides saved config / BENCH_MODEL; adds openai/ prefix automatically if missing).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key forwarded to Harbor agents (overrides saved config / BENCH_API_KEY / OPENAI_API_KEY).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Harbor n_concurrent_trials (default: saved config or 1; use 2-4 on multi-slot servers).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Optional pinned sampling temperature passed to Penna and MeteringProxy.",
    )
    parser.add_argument(
        "--top-p",
        type=float,
        default=None,
        help="Optional pinned top_p passed to Penna and MeteringProxy.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="Optional pinned max_tokens passed to Penna and MeteringProxy.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional pinned RNG seed passed to Penna and MeteringProxy.",
    )
    parser.add_argument(
        "--sampling-json",
        default="",
        help="Optional JSON object of pinned sampling parameters (overridden by explicit flags).",
    )
    parser.add_argument(
        "--allow-web",
        action="store_true",
        help="Allow web/browser tools inside Penna containers (default: disabled for fair offline grading).",
    )
    parser.add_argument(
        "--metering-log",
        default="",
        help="Optional JSONL file path for MeteringProxy wire-level call logging.",
    )
    parser.add_argument(
        "--wheelhouse-dir",
        default="",
        help="Optional host wheelhouse directory uploaded to containers to avoid PyPI downloads.",
    )
    parser.add_argument(
        "--ephemeral-harbor",
        action="store_true",
        help="Invoke Harbor via `uvx --from harbor harbor` instead of a globally installed CLI.",
    )
    parser.add_argument(
        "--proxy-port",
        type=int,
        default=18080,
        help="Localhost-to-Docker proxy listen port (default: 18080).",
    )
    parser.add_argument(
        "--no-proxy",
        action="store_true",
        help="Skip host_proxy.py and pass --base-url directly to containers.",
    )
    parser.add_argument(
        "--skip-wheel-build",
        action="store_true",
        help="Reuse existing dist/penna-*.whl instead of running `uv build --wheel`.",
    )
    parser.add_argument(
        "--job-name",
        default="",
        help="Optional explicit Harbor job_name override.",
    )
    parser.add_argument(
        "--job-dir",
        default="",
        help="Optional Harbor job directory path used with --export-scorecard.",
    )
    parser.add_argument(
        "--export-scorecard",
        default="",
        help="Export a Harbor job into unified run_meta.json + results.json in this output directory.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate runtime YAML and validate via `harbor run --print-config` without launching containers.",
    )
    parser.add_argument(
        "--pack",
        default="",
        help="Pack a Harbor job directory (e.g. benchmarks/harbor/jobs/<job>) into a portable v2 .tar.gz archive.",
    )
    parser.add_argument(
        "--unpack",
        default="",
        help="Unpack and SHA-256 verify a Harbor .tar.gz bundle into benchmarks/harbor/jobs/.",
    )
    parser.add_argument(
        "--bundle-out",
        default="",
        help="Optional output archive path for --pack.",
    )
    parser.add_argument(
        "--dest-dir",
        default="",
        help="Optional destination root directory for --unpack (default: benchmarks/harbor/jobs).",
    )
    args = parser.parse_args(argv)
    cfg, _, _ = load_effective_config(
        config_path=args.config or None,
        require_explicit_exists=bool(args.config),
    )
    if args.base_url is None:
        args.base_url = cfg.base_url
    if args.model is None:
        args.model = cfg.model
    if args.api_key is None:
        args.api_key = cfg.api_key
    if args.concurrency is None:
        args.concurrency = cfg.concurrency
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.pack:
        bundle_out = Path(args.bundle_out) if args.bundle_out else None
        out = pack_job_dir(Path(args.pack), bundle_out=bundle_out)
        size_mb = out.stat().st_size / (1024 * 1024)
        print(f"[harbor] packed v2 bundle: {out} ({size_mb:.2f} MB)")
        return 0

    if args.unpack:
        dest_root = Path(args.dest_dir) if args.dest_dir else JOBS_DIR
        target = unpack_job_bundle(Path(args.unpack), dest_root=dest_root)
        print(f"[harbor] unpacked and verified job: {target}")
        return 0

    if args.export_scorecard and args.job_dir:
        proxy_log = Path(args.metering_log) if args.metering_log else None
        meta_path, results_path, count = export_scorecard_dir(
            Path(args.job_dir),
            Path(args.export_scorecard),
            proxy_log_path=proxy_log,
            model_override=args.model or "",
        )
        print(
            f"[harbor] exported {count} trials -> {meta_path} and {results_path}",
            flush=True,
        )
        return 0

    cfg = build_run_config(args)
    yaml_text = render_harbor_yaml(cfg)
    env = _runtime_env(cfg)

    if sys.platform.startswith("linux") and cfg.endpoint.use_proxy:
        bridge_hint = (
            f" Detected Docker bridge IP: {cfg.endpoint.linux_bridge_ip} "
            f"(alternative: --base-url http://{cfg.endpoint.linux_bridge_ip}:{cfg.endpoint.proxy_port}/v1 --no-proxy)."
            if cfg.endpoint.linux_bridge_ip
            else ""
        )
        extra_hint = (
            f" Ensure container extra_hosts includes {list(cfg.endpoint.extra_hosts)}."
            if cfg.endpoint.extra_hosts
            else ""
        )
        print(
            "[harbor] Linux Docker networking note: containers target host.docker.internal "
            f"via MeteringProxy.{extra_hint}{bridge_hint}",
            flush=True,
        )

    if args.dry_run:
        print("=== Generated Harbor Runtime Config ===")
        print(yaml_text, end="")
        print("=== Endpoint Plan ===")
        print(
            f"host_base_url={cfg.endpoint.host_base_url} | "
            f"container_base_url={cfg.endpoint.container_base_url} | "
            f"use_proxy={cfg.endpoint.use_proxy}"
        )
        harbor_bin = _find_harbor_cli(env)
        with tempfile.TemporaryDirectory(prefix="penna-harbor-cfg-") as tmpdir:
            cfg_path = Path(tmpdir) / f"{cfg.job_name}.yaml"
            cfg_path.write_text(yaml_text, encoding="utf-8")
            if harbor_bin or args.ephemeral_harbor:
                cmd = build_harbor_invocation(
                    ["run", "--config", str(cfg_path), "--print-config"],
                    env=env,
                    ephemeral=bool(args.ephemeral_harbor),
                )
                print(f"[harbor] running: {' '.join(cmd)}", flush=True)
                proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False)
                return proc.returncode
            print(
                "[harbor] harbor CLI not found on PATH; skipped `harbor run --print-config`. "
                "Pass --ephemeral-harbor or install with: uv tool install harbor"
            )
            return 0

    _ensure_docker(env)
    harbor_prefix = _ensure_harbor_cmd(env, ephemeral=bool(args.ephemeral_harbor))
    if "penna" in cfg.agents:
        _ensure_penna_wheel(env, skip_build=args.skip_wheel_build)

    proxy_proc: subprocess.Popen[bytes] | None = None
    with tempfile.TemporaryDirectory(prefix="penna-harbor-cfg-") as tmpdir:
        cfg_path = Path(tmpdir) / f"{cfg.job_name}.yaml"
        cfg_path.write_text(yaml_text, encoding="utf-8")
        try:
            if cfg.endpoint.use_proxy:
                proxy_proc = _start_host_proxy(cfg, env)
            print(
                f"[harbor] launching Stage {cfg.stage} ({cfg.job_name}) "
                f"dataset={cfg.dataset_name}@{cfg.dataset_version or 'latest'} "
                f"trials={cfg.n_attempts} concurrency={cfg.concurrency}",
                flush=True,
            )
            proc = subprocess.run(
                [*harbor_prefix, "run", "--config", str(cfg_path), "--yes"],
                cwd=REPO_ROOT,
                env=env,
                check=False,
            )
            if proc.returncode == 0:
                job_path = Path(cfg.jobs_dir) / cfg.job_name
                print(
                    f"[harbor] done. Inspect with: harbor view {cfg.jobs_dir}\n"
                    f"[harbor] pack with: uv run python benchmarks/harbor/run_harbor.py "
                    f"--pack {cfg.jobs_dir}/{cfg.job_name}",
                    flush=True,
                )
                if args.export_scorecard and job_path.is_dir():
                    proxy_log = Path(cfg.metering_log) if cfg.metering_log else None
                    meta_path, results_path, count = export_scorecard_dir(
                        job_path,
                        Path(args.export_scorecard),
                        proxy_log_path=proxy_log,
                        model_override=cfg.harbor_model,
                    )
                    print(
                        f"[harbor] exported {count} trials -> {meta_path} and {results_path}",
                        flush=True,
                    )
            return proc.returncode
        finally:
            _stop_process(proxy_proc)


if __name__ == "__main__":
    sys.exit(main())
