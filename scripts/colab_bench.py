"""Automate Google Colab GPU inference provisioning and local Penna benchmark runs.

Provisions a billable Colab GPU runtime via ``colab`` CLI, boots an
OpenAI-compatible inference server (``vLLM`` with prefix caching by default, or
``llama-server``), opens an OpenSSH local port-forward tunnel using
``colab ssh --proxy-mode``, runs ``benchmarks/run_bench.py`` locally with
``--resume --metering-proxy --enforce-sampling``, and unconditionally stops the
Colab VM in a ``finally`` block so Compute Units never leak.

Examples:
    # Preview commands without allocating a Colab VM (0 Compute Units)
    uv run python scripts/colab_bench.py --model Qwen/Qwen3.5-35B-A3B --gpu A100 --phase quick --dry-run

    # Phase 0 gate only
    uv run python scripts/colab_bench.py --model Qwen/Qwen3.5-35B-A3B --gpu A100 --phase gate

    # Phase 0 gate + Phase 1 all-track quick suite with raw,minimal,penna
    uv run python scripts/colab_bench.py --model Qwen/Qwen3.5-35B-A3B --gpu A100 --phase quick --harnesses raw,minimal,penna

    # Keep only the tunneled endpoint alive for Harbor Docker or manual runs
    uv run python scripts/colab_bench.py --model Qwen/Qwen3.5-35B-A3B --gpu A100 --phase serve-only
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_BENCH_SCRIPT = REPO_ROOT / "benchmarks" / "run_bench.py"
DEFAULT_GATE_MANIFEST = REPO_ROOT / "benchmarks" / "manifests" / "harness_gate_v1.json"

SUPPORTED_GPUS: tuple[str, ...] = ("T4", "L4", "G4", "A100", "H100")
SINGLE_SHAPE_GPUS: frozenset[str] = frozenset({"L4", "G4", "H100"})
SUPPORTED_ENGINES: tuple[str, ...] = ("vllm", "llamacpp")
SUPPORTED_PHASES: tuple[str, ...] = ("gate", "quick", "coverage", "full", "single", "serve-only")
QUICK_TRACK_ORDER: tuple[str, ...] = ("security", "harness", "workspace", "aa", "open")
FULL_VALID_TRACKS: tuple[str, ...] = ("security", "harness", "workspace", "aa", "open")
TOOL_MANDATORY_TRACKS: frozenset[str] = frozenset({"security", "harness"})
HARNESS_CORE_AXES: tuple[str, ...] = (
    "compaction_retention",
    "memory_cross_session",
    "subagent_collab",
    "edit_protocol",
    "tool_scaling",
    "compaction_probes",
)
HARNESS_MEMORY_AXES: tuple[str, ...] = ("open_memory_locomo",)
OPEN_DEDUP_AXES: tuple[str, ...] = (
    "open_bfcl_v4_memory",
    "open_bfcl_v4_irr",
    "open_tau_bench",
    "open_canitedit",
    "open_refactorbench",
)


@dataclass(frozen=True)
class BenchStep:
    """Single local ``benchmarks/run_bench.py`` invocation plan."""

    label: str
    results_dir: Path
    args: tuple[str, ...]


@dataclass(frozen=True)
class ColabBenchConfig:
    """Validated configuration for a Colab-backed benchmark run."""

    model: str
    served_model_name: str
    gpu: str
    high_mem: bool
    session: str
    engine: str
    phase: str
    harnesses: tuple[str, ...]
    gate_harnesses: tuple[str, ...]
    gate_manifest: Path
    skip_gate: bool
    tracks: tuple[str, ...]
    single_track: str
    single_profile: str
    single_tier: int | None
    axes: str
    limit: int | None
    trials: int
    workers: int
    max_model_len: int
    gpu_memory_utilization: float
    tool_call_parser: str
    reasoning_parser: str
    trust_remote_code: bool
    extra_server_args: tuple[str, ...]
    hf_token_env: str
    local_port: int
    remote_port: int
    results_root: Path
    temperature: float
    seed: int
    task_timeout: float
    startup_timeout: int = 1200
    identity: Path | None = None
    keep_session: bool = False
    reuse_session: bool = False
    dry_run: bool = False
    record_cassette: bool = True
    include_raw_on_tool_tracks: bool = False
    keep_duplicate_axes: bool = False
    extra_bench_args: tuple[str, ...] = field(default_factory=tuple)


def resolve_vllm_server_settings(
    model: str,
    *,
    tool_call_parser: str,
    reasoning_parser: str,
    trust_remote_code: bool,
) -> tuple[str, str, bool]:
    """Resolve model-aware vLLM parser and remote-code defaults without clobbering overrides."""
    is_qwen4 = "qwen4" in model.lower()
    raw_tool = tool_call_parser.strip()
    raw_reasoning = reasoning_parser.strip()

    if raw_tool.lower() == "auto":
        resolved_tool = "qwen4" if is_qwen4 else "hermes"
    else:
        resolved_tool = raw_tool

    if raw_reasoning.lower() == "auto":
        resolved_reasoning = "qwen4" if is_qwen4 else ""
    else:
        resolved_reasoning = raw_reasoning

    resolved_trust = bool(trust_remote_code or is_qwen4)
    return resolved_tool, resolved_reasoning, resolved_trust


def harnesses_for_track(
    track: str,
    harnesses: tuple[str, ...],
    *,
    include_raw_on_tool_tracks: bool = False,
) -> tuple[str, ...]:
    """Drop tool-less ``raw`` baseline on tool-mandatory tracks unless explicitly kept."""
    if track not in TOOL_MANDATORY_TRACKS or include_raw_on_tool_tracks:
        return harnesses
    filtered = tuple(h for h in harnesses if h != "raw")
    return filtered or harnesses


def sanitize_slug(raw: str) -> str:
    """Convert a model name or label into a filesystem-safe slug."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-.")
    return cleaned or "model"


def resolve_colab_executable() -> str:
    """Locate the ``colab`` CLI executable on PATH or under ``~/.local/bin``."""
    found = shutil.which("colab")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / ("colab.exe" if sys.platform == "win32" else "colab"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(
        "Could not find 'colab' CLI on PATH or in ~/.local/bin. "
        "Install it with: uv tool install google-colab-cli"
    )


def resolve_ssh_executable() -> str:
    """Locate the native OpenSSH ``ssh`` client executable."""
    found = shutil.which("ssh")
    if found:
        return found
    if sys.platform == "win32":
        system_ssh = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
        if system_ssh.is_file():
            return str(system_ssh)
    raise FileNotFoundError("Could not find 'ssh' executable on PATH.")


def ensure_ssh_keypair(identity: Path | None, *, dry_run: bool) -> tuple[Path, Path]:
    """Return ``(private_key, public_key)`` for ``colab ssh --proxy-mode``.

    Checks ``identity`` if supplied, then ``~/.ssh/id_ed25519`` and
    ``~/.ssh/id_ecdsa``. If no key exists, uses an isolated
    ``~/.ssh/penna_colab_ed25519`` keypair (created on demand unless
    ``dry_run=True``) so the user's primary SSH keys are never overwritten.
    """
    ssh_dir = Path.home() / ".ssh"
    if identity is not None:
        priv = identity.expanduser().resolve()
        pub = Path(f"{priv}.pub")
        if not dry_run and (not priv.is_file() or not pub.is_file()):
            raise FileNotFoundError(f"SSH identity keypair not found: {priv} / {pub}")
        return priv, pub

    for name in ("id_ed25519", "id_ecdsa", "penna_colab_ed25519"):
        priv = ssh_dir / name
        pub = ssh_dir / f"{name}.pub"
        if priv.is_file() and pub.is_file():
            return priv, pub

    priv = ssh_dir / "penna_colab_ed25519"
    pub = ssh_dir / "penna_colab_ed25519.pub"
    if dry_run:
        return priv, pub

    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise FileNotFoundError(
            "No SSH key found in ~/.ssh and 'ssh-keygen' is unavailable. "
            "Create a key or pass --identity PATH."
        )
    ssh_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [keygen, "-t", "ed25519", "-N", "", "-C", "penna-colab-bench", "-f", str(priv)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0 or not pub.is_file():
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"ssh-keygen failed ({proc.returncode}): {detail}")
    print(f"[colab-bench] generated isolated SSH keypair: {priv}", flush=True)
    return priv, pub


def _quote_proxy_arg(value: str) -> str:
    """Format a path or argument safely for OpenSSH ``ProxyCommand`` on all OSes."""
    posix = value.replace("\\", "/")
    if any(ch.isspace() for ch in posix) or '"' in posix:
        escaped = posix.replace('"', '\\"')
        return f'"{escaped}"'
    return posix


def effective_high_mem(gpu: str, high_mem: bool) -> bool:
    """Return whether ``--high-mem`` should be passed for the given Colab GPU."""
    return bool(high_mem and gpu not in SINGLE_SHAPE_GPUS)


def build_provision_command(
    colab_bin: str,
    session: str,
    gpu: str,
    high_mem: bool,
) -> list[str]:
    """Build the ``colab new`` command, omitting ``--high-mem`` for single-shape GPUs."""
    cmd = [colab_bin, "new", "-s", session, "--gpu", gpu]
    if effective_high_mem(gpu, high_mem):
        cmd.append("--high-mem")
    return cmd


def build_ssh_tunnel_command(
    *,
    ssh_bin: str,
    colab_bin: str,
    session: str,
    local_port: int,
    remote_port: int,
    private_key: Path,
    public_key: Path,
) -> list[str]:
    """Build the OpenSSH command that forwards ``127.0.0.1:local_port`` to Colab."""
    proxy_cmd = " ".join(
        [
            _quote_proxy_arg(colab_bin),
            "ssh",
            "--proxy-mode",
            "-s",
            _quote_proxy_arg(session),
            "-i",
            _quote_proxy_arg(str(public_key)),
        ]
    )
    return [
        ssh_bin,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        f"UserKnownHostsFile={os.devnull}",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-i",
        str(private_key),
        "-L",
        f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        "-o",
        f"ProxyCommand={proxy_cmd}",
        "root@colab",
    ]


def build_remote_start_script(config: ColabBenchConfig) -> str:
    """Generate the self-contained Python script run on Colab to start or reuse the model server."""
    if config.engine == "vllm":
        server_cmd: list[str] = [
            "vllm",
            "serve",
            config.model,
            "--served-model-name",
            config.served_model_name,
            "--host",
            "127.0.0.1",
            "--port",
            str(config.remote_port),
            "--max-model-len",
            str(config.max_model_len),
            "--gpu-memory-utilization",
            f"{config.gpu_memory_utilization:.2f}",
            "--enable-prefix-caching",
        ]
        if not any(
            flag in config.extra_server_args
            for flag in (
                "--enable-prompt-tokens-details",
                "--no-enable-prompt-tokens-details",
                "--disable-prompt-tokens-details",
            )
        ):
            server_cmd.append("--enable-prompt-tokens-details")
        if config.trust_remote_code and "--trust-remote-code" not in config.extra_server_args:
            server_cmd.append("--trust-remote-code")
        if config.tool_call_parser and config.tool_call_parser.lower() != "none":
            server_cmd.extend(
                [
                    "--enable-auto-tool-choice",
                    "--tool-call-parser",
                    config.tool_call_parser,
                ]
            )
        if config.reasoning_parser and config.reasoning_parser.lower() != "none":
            server_cmd.extend(["--reasoning-parser", config.reasoning_parser])
        server_cmd.extend(config.extra_server_args)
    else:
        server_cmd = [
            "llama-server",
            "-m",
            config.model,
            "--alias",
            config.served_model_name,
            "--host",
            "127.0.0.1",
            "--port",
            str(config.remote_port),
            "-c",
            str(config.max_model_len),
            "-np",
            "1",
            "--jinja",
            "-ngl",
            "999",
        ]
        server_cmd.extend(config.extra_server_args)

    payload = {
        "engine": config.engine,
        "remote_port": config.remote_port,
        "startup_timeout": config.startup_timeout,
        "server_cmd": server_cmd,
        "min_vllm_version": "0.36.0",
        "served_model_name": config.served_model_name,
        "reuse_running": bool(config.reuse_session),
    }
    payload_json = json.dumps(payload, ensure_ascii=True)
    return f"""import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CFG = json.loads({payload_json!r})
ENGINE = CFG["engine"]
PORT = int(CFG["remote_port"])
TIMEOUT = int(CFG["startup_timeout"])
SERVER_CMD = list(CFG["server_cmd"])
MIN_VLLM_VERSION = str(CFG["min_vllm_version"])
SERVED_MODEL_NAME = str(CFG["served_model_name"])
REUSE_RUNNING = bool(CFG["reuse_running"])
LOG_PATH = Path("/content/penna_eval_server.log")
PID_PATH = Path("/content/penna_eval_server.pid")


def _parse_version_tuple(raw: str) -> tuple[int, int, int]:
    parts: list[int] = []
    for token in raw.strip().split("."):
        match = re.match(r"^(\\d+)", token.strip())
        if match is None:
            break
        parts.append(int(match.group(1)))
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


gpu = subprocess.run(
    ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
    capture_output=True,
    text=True,
    check=False,
)
print("[colab-remote] GPU:", gpu.stdout.strip() if gpu.returncode == 0 else "unavailable", flush=True)

engine_upgraded = False
if ENGINE == "vllm":
    min_ver = _parse_version_tuple(MIN_VLLM_VERSION)
    installed_raw: str | None = None
    try:
        installed_raw = importlib.metadata.version("vllm")
    except importlib.metadata.PackageNotFoundError:
        installed_raw = None
    has_vllm_bin = shutil.which("vllm") is not None
    has_min_version = (
        installed_raw is not None and _parse_version_tuple(installed_raw) >= min_ver
    )
    if not has_vllm_bin or not has_min_version:
        pkg_spec = f"vllm>={{MIN_VLLM_VERSION}}"
        print(
            f"[colab-remote] Installing/upgrading {{pkg_spec}} (current={{installed_raw or 'missing'}})...",
            flush=True,
        )
        installer = (
            ["uv", "pip", "install", "--system", "-q", pkg_spec]
            if shutil.which("uv")
            else [sys.executable, "-m", "pip", "install", "-q", pkg_spec]
        )
        subprocess.run(installer, check=True)
        engine_upgraded = True
elif ENGINE == "llamacpp" and not shutil.which("llama-server"):
    raise RuntimeError("llama-server is not installed on the Colab VM. Install llama.cpp first or use --engine vllm.")

if REUSE_RUNNING and not engine_upgraded:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{{PORT}}/v1/models", timeout=3) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                ids = [item.get("id") for item in body.get("data", []) if isinstance(item, dict)]
                if SERVED_MODEL_NAME in ids:
                    print(
                        f"[colab-remote] REUSING already-running server for {{SERVED_MODEL_NAME}}",
                        flush=True,
                    )
                    sys.exit(0)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass

if PID_PATH.is_file():
    try:
        old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        os.kill(old_pid, 15)
        time.sleep(2)
    except (OSError, ValueError):
        pass

print("[colab-remote] Launching:", " ".join(SERVER_CMD), flush=True)
log_fh = LOG_PATH.open("w", encoding="utf-8")
proc = subprocess.Popen(
    SERVER_CMD,
    stdout=log_fh,
    stderr=subprocess.STDOUT,
    start_new_session=True,
)
PID_PATH.write_text(str(proc.pid), encoding="utf-8")
print(f"[colab-remote] PID={{proc.pid}}, polling http://127.0.0.1:{{PORT}}/v1/models (timeout={{TIMEOUT}}s)...", flush=True)

deadline = time.monotonic() + TIMEOUT
elapsed = 0
while time.monotonic() < deadline:
    rc = proc.poll()
    if rc is not None:
        tail = "\\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-50:])
        raise RuntimeError(f"Server exited early (rc={{rc}}). Log tail:\\n{{tail}}")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{{PORT}}/v1/models", timeout=3) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                ids = [item.get("id") for item in body.get("data", []) if isinstance(item, dict)]
                print(f"[colab-remote] READY in {{elapsed}}s; models={{ids}}", flush=True)
                sys.exit(0)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass
    time.sleep(3)
    elapsed += 3
    if elapsed % 15 == 0:
        print(f"[colab-remote] still loading ({{elapsed}}s/{{TIMEOUT}}s)...", flush=True)

tail = "\\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-50:])
raise TimeoutError(f"Server did not become ready within {{TIMEOUT}}s. Log tail:\\n{{tail}}")
"""


def build_remote_server_script(config: ColabBenchConfig) -> str:
    """Backward-compatible alias for ``build_remote_start_script``."""
    return build_remote_start_script(config)


def build_benchmark_steps(config: ColabBenchConfig) -> list[BenchStep]:
    """Build the ordered list of local ``benchmarks/run_bench.py`` commands."""
    base_url = f"http://127.0.0.1:{config.local_port}/v1"
    common: list[str] = [
        "--base-url",
        base_url,
        "--model",
        config.served_model_name,
        "--workers",
        str(config.workers),
        "--temperature",
        str(config.temperature),
        "--seed",
        str(config.seed),
        "--timeout",
        str(config.task_timeout),
        "--metering-proxy",
        "--enforce-sampling",
        "--export-atif",
        "--resume",
    ]
    if config.extra_bench_args:
        common.extend(config.extra_bench_args)

    steps: list[BenchStep] = []

    def _with_cassette(out_dir: Path) -> list[str]:
        if not config.record_cassette:
            return []
        return ["--record-cassette", str(out_dir / "cassettes")]

    def add_gate_step() -> None:
        gate_dir = config.results_root / "phase0_harness_gate"
        gate_args = [
            "--gate",
            str(config.gate_manifest),
            "--harnesses",
            ",".join(config.gate_harnesses),
            *common,
            *_with_cassette(gate_dir),
            "--results-dir",
            str(gate_dir),
        ]
        steps.append(BenchStep(label="phase0_harness_gate", results_dir=gate_dir, args=tuple(gate_args)))

    def _append_track_step(
        *,
        label: str,
        track: str,
        profile: str | None = None,
        tier: int | None = None,
        axes: str = "",
        harnesses_override: tuple[str, ...] | None = None,
    ) -> None:
        out_dir = config.results_root / label
        track_harnesses = (
            harnesses_override
            if harnesses_override is not None
            else harnesses_for_track(
                track,
                config.harnesses,
                include_raw_on_tool_tracks=config.include_raw_on_tool_tracks,
            )
        )
        track_args: list[str] = ["--track", track]
        if tier is not None:
            track_args.extend(["--tier", str(tier)])
        elif profile is not None:
            track_args.extend(["--profile", profile])
        if axes:
            track_args.extend(["--axes", axes])
        if config.trials > 1:
            track_args.extend(["--trials", str(config.trials)])
        if config.limit is not None:
            track_args.extend(["--limit", str(config.limit)])
        track_args.extend(
            [
                "--harnesses",
                ",".join(track_harnesses),
                *common,
                *_with_cassette(out_dir),
                "--results-dir",
                str(out_dir),
            ]
        )
        steps.append(BenchStep(label=label, results_dir=out_dir, args=tuple(track_args)))

    if config.phase == "serve-only":
        return steps

    if config.phase == "gate":
        add_gate_step()
        return steps

    if config.phase == "coverage":
        if not config.skip_gate:
            add_gate_step()
        tracks = config.tracks or QUICK_TRACK_ORDER
        dedup_open = ("aa" in tracks and "open" in tracks) and not config.keep_duplicate_axes
        for track in tracks:
            if track == "security":
                _append_track_step(label="stage1_full_security", track="security", profile="full")
            elif track == "harness":
                _append_track_step(
                    label="stage1_full_harness_core",
                    track="harness",
                    profile="full",
                    axes=",".join(HARNESS_CORE_AXES),
                )
                _append_track_step(
                    label="stage1_full_harness_compaction_stress",
                    track="harness",
                    profile="full",
                    axes="compaction_retention,compaction_probes",
                    harnesses_override=("penna_compact_stress",),
                )
                _append_track_step(
                    label="stage1_quick_harness_memory",
                    track="harness",
                    profile="quick",
                    axes=",".join(HARNESS_MEMORY_AXES),
                )
            elif track == "workspace":
                _append_track_step(label="stage2_quick_workspace", track="workspace", tier=2)
            elif track == "aa":
                _append_track_step(label="stage2_quick_aa", track="aa", profile="quick")
            elif track == "open":
                _append_track_step(
                    label="stage2_quick_open",
                    track="open",
                    profile="quick",
                    axes=",".join(OPEN_DEDUP_AXES) if dedup_open else "",
                )
        return steps

    if config.phase == "quick":
        if not config.skip_gate:
            add_gate_step()
        tracks = config.tracks or QUICK_TRACK_ORDER
        dedup_open = ("aa" in tracks and "open" in tracks) and not config.keep_duplicate_axes
        for track in tracks:
            _append_track_step(
                label=f"phase1_quick_{track}",
                track=track,
                tier=2 if track == "workspace" else None,
                profile=None if track == "workspace" else "quick",
                axes=",".join(OPEN_DEDUP_AXES) if (track == "open" and dedup_open) else "",
            )
        return steps

    if config.phase == "full":
        if not config.tracks:
            raise ValueError(
                "--phase full requires explicit --tracks (for example: --tracks harness or --tracks workspace) "
                "so each long track runs cleanly within one Colab session."
            )
        dedup_open = ("aa" in config.tracks and "open" in config.tracks) and not config.keep_duplicate_axes
        for track in config.tracks:
            _append_track_step(
                label=f"phase2_full_{track}",
                track=track,
                tier=3 if track == "workspace" else None,
                profile=None if track == "workspace" else "full",
                axes=",".join(OPEN_DEDUP_AXES) if (track == "open" and dedup_open) else "",
            )
        return steps

    # phase == "single"
    track = config.single_track
    _append_track_step(
        label=f"single_{track}",
        track=track,
        tier=config.single_tier,
        profile=None if config.single_tier is not None else config.single_profile,
        axes=config.axes,
    )
    return steps


def _redact_cmd_for_log(cmd: list[str]) -> str:
    """Format a subprocess argv list for logging while redacting ``--env KEY=VAL`` secrets."""
    redacted: list[str] = []
    redact_next = False
    for token in cmd:
        if redact_next:
            key, sep, _val = token.partition("=")
            redacted.append(f"{key}=***" if sep else "***")
            redact_next = False
        elif token == "--env":
            redacted.append(token)
            redact_next = True
        elif token.startswith("--env="):
            rest = token[len("--env=") :]
            key, sep, _val = rest.partition("=")
            redacted.append(f"--env={key}=***" if sep else "--env=***")
        else:
            redacted.append(token)
    return " ".join(redacted)


def _run_checked(cmd: list[str], *, label: str) -> None:
    print(f"[colab-bench] {label}: {_redact_cmd_for_log(cmd)}", flush=True)
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{label} failed with exit code {proc.returncode}")


def _print_usage(colab_bin: str, *, label: str) -> None:
    print(f"[colab-bench] {label} (colab usage):", flush=True)
    subprocess.run([colab_bin, "usage"], check=False)


def _stop_session_safely(colab_bin: str, session: str) -> None:
    print(f"[colab-bench] stopping Colab session '{session}' to protect Compute Units...", flush=True)
    proc = subprocess.run(
        [colab_bin, "stop", "-s", session],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode == 0:
        print(f"[colab-bench] session '{session}' stopped.", flush=True)
    else:
        print(
            f"[colab-bench] warning: colab stop exited {proc.returncode}: {output}",
            file=sys.stderr,
            flush=True,
        )


def _wait_local_endpoint(local_port: int, tunnel_proc: subprocess.Popen[str], timeout_s: int = 60) -> list[str]:
    url = f"http://127.0.0.1:{local_port}/v1/models"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rc = tunnel_proc.poll()
        if rc is not None:
            raise RuntimeError(f"SSH tunnel exited early with code {rc}")
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    items = data.get("data", [])
                    if isinstance(items, list):
                        return [str(m.get("id", "")) for m in items if isinstance(m, dict)]
                    return []
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            time.sleep(1.5)
    raise TimeoutError(f"Local tunneled endpoint did not respond at {url} within {timeout_s}s")


def _terminate_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def run_colab_benchmark(config: ColabBenchConfig) -> int:
    """Execute or dry-run the configured Colab benchmark pipeline."""
    steps = build_benchmark_steps(config)

    if config.dry_run:
        colab_bin = shutil.which("colab") or "colab"
        ssh_bin = shutil.which("ssh") or "ssh"
        priv_key, pub_key = ensure_ssh_keypair(config.identity, dry_run=True)
        tunnel_cmd = build_ssh_tunnel_command(
            ssh_bin=ssh_bin,
            colab_bin=colab_bin,
            session=config.session,
            local_port=config.local_port,
            remote_port=config.remote_port,
            private_key=priv_key,
            public_key=pub_key,
        )
        use_high_mem = effective_high_mem(config.gpu, config.high_mem)
        print("=== Colab Benchmark Plan (--dry-run, 0 Compute Units spent) ===")
        print(f"Session:      {config.session} (gpu={config.gpu}, high_mem={use_high_mem}, reuse={config.reuse_session})")
        print(f"Model:        {config.model} (served as: {config.served_model_name})")
        print(f"Engine:       {config.engine} (max_len={config.max_model_len}, util={config.gpu_memory_utilization}, workers={config.workers})")
        print(f"Results root: {config.results_root}")
        print(f"Auto-stop:    {not config.keep_session}")
        if config.high_mem and not use_high_mem:
            print(
                f"[colab-bench] note: omitting --high-mem for single-shape GPU {config.gpu} (Colab rejects shape=hm)."
            )
        print("\n1. Provision command:")
        prov_cmd = build_provision_command(colab_bin, config.session, config.gpu, config.high_mem)
        print("  ", " ".join(prov_cmd))
        print("\n2. SSH tunnel command:")
        print("  ", " ".join(tunnel_cmd))
        print(f"\n3. Local benchmark steps ({len(steps)}):")
        for idx, step in enumerate(steps, start=1):
            print(f"  [{idx}/{len(steps)}] {step.label}")
            print("    ", sys.executable, str(RUN_BENCH_SCRIPT), " ".join(step.args))
        if config.phase == "serve-only":
            print(f"  (serve-only mode: exposes http://127.0.0.1:{config.local_port}/v1 until Ctrl+C)")
        print("\n4. Cleanup (always in finally unless --keep-session):")
        print(f"   {colab_bin} stop -s {config.session}")
        return 0

    colab_bin = resolve_colab_executable()
    ssh_bin = resolve_ssh_executable()
    priv_key, pub_key = ensure_ssh_keypair(config.identity, dry_run=False)
    config.results_root.mkdir(parents=True, exist_ok=True)

    def _handle_signal(signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f"Received signal {signum}")

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    tunnel_proc: subprocess.Popen[str] | None = None
    session_started = False
    exit_code = 0

    try:
        _print_usage(colab_bin, label="Before run")

        if not config.reuse_session:
            if config.high_mem and config.gpu in SINGLE_SHAPE_GPUS:
                print(
                    f"[colab-bench] note: omitting --high-mem for single-shape GPU {config.gpu} (Colab rejects shape=hm).",
                    flush=True,
                )
            prov_cmd = build_provision_command(colab_bin, config.session, config.gpu, config.high_mem)
            _run_checked(prov_cmd, label="Provision Colab GPU")
            session_started = True
        else:
            session_started = True

        remote_script = build_remote_start_script(config)
        exec_cmd = [
            colab_bin,
            "exec",
            "-s",
            config.session,
            "--timeout",
            str(config.startup_timeout + 120),
        ]
        hf_token = os.environ.get(config.hf_token_env, "").strip()
        if hf_token:
            exec_cmd.extend(["--env", f"HF_TOKEN={hf_token}"])

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix="_colab_server.py",
            encoding="utf-8",
            delete=False,
        ) as tmp_file:
            tmp_file.write(remote_script)
            tmp_path = Path(tmp_file.name)
        try:
            exec_cmd.extend(["-f", str(tmp_path)])
            _run_checked(exec_cmd, label="Start remote inference server")
        finally:
            tmp_path.unlink(missing_ok=True)

        tunnel_cmd = build_ssh_tunnel_command(
            ssh_bin=ssh_bin,
            colab_bin=colab_bin,
            session=config.session,
            local_port=config.local_port,
            remote_port=config.remote_port,
            private_key=priv_key,
            public_key=pub_key,
        )
        print(f"[colab-bench] opening SSH tunnel 127.0.0.1:{config.local_port} -> remote:{config.remote_port}...", flush=True)
        tunnel_proc = subprocess.Popen(
            tunnel_cmd,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        models = _wait_local_endpoint(config.local_port, tunnel_proc, timeout_s=60)
        print(
            f"[colab-bench] tunnel ready at http://127.0.0.1:{config.local_port}/v1 (models={models})",
            flush=True,
        )

        if config.phase == "serve-only":
            print(
                f"[colab-bench] serve-only active at http://127.0.0.1:{config.local_port}/v1 "
                f"(model={config.served_model_name}). Press Ctrl+C to stop and release Colab VM.",
                flush=True,
            )
            while tunnel_proc.poll() is None:
                time.sleep(2.0)
            raise RuntimeError(f"SSH tunnel closed unexpectedly (rc={tunnel_proc.returncode})")

        for idx, step in enumerate(steps, start=1):
            print(f"\n=== [{idx}/{len(steps)}] Running {step.label} ===", flush=True)
            cmd = [sys.executable, str(RUN_BENCH_SCRIPT), *step.args]
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
            if proc.returncode != 0:
                print(
                    f"[colab-bench] step '{step.label}' exited with code {proc.returncode}.",
                    file=sys.stderr,
                    flush=True,
                )
                exit_code = proc.returncode
                if step.label == "phase0_harness_gate":
                    print(
                        "[colab-bench] Phase 0 gate failed; aborting downstream phases to save Compute Units.",
                        file=sys.stderr,
                        flush=True,
                    )
                    break
        return exit_code
    except KeyboardInterrupt:
        print("\n[colab-bench] interrupted by user; cleaning up...", file=sys.stderr, flush=True)
        return 130
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_sigterm)
        _terminate_process(tunnel_proc)
        if session_started and not config.keep_session:
            _stop_session_safely(colab_bin, config.session)
            _print_usage(colab_bin, label="After stop")
        elif session_started:
            print(
                f"[colab-bench] --keep-session set; remember to run: colab stop -s {config.session}",
                flush=True,
            )


def parse_csv_tuple(raw: str) -> tuple[str, ...]:
    """Split a comma-separated CLI option into normalized non-empty items."""
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``scripts/colab_bench.py``."""
    parser = argparse.ArgumentParser(
        description="Provision a Google Colab GPU endpoint via colab CLI, run Penna benchmarks locally over SSH port-forward, and always stop the Colab VM on exit.",
    )
    parser.add_argument("--model", required=True, help="HuggingFace model ID (for vLLM) or remote GGUF path (for llamacpp).")
    parser.add_argument("--served-model-name", default="", help="Model alias exposed by /v1/models (defaults to --model).")
    parser.add_argument("--gpu", choices=SUPPORTED_GPUS, default="A100", help="Colab GPU accelerator (default: A100).")
    parser.add_argument(
        "--high-mem",
        action="store_true",
        help="Pass --high-mem to colab new (omitted for single-shape GPUs: L4, G4, H100).",
    )
    parser.add_argument("--session", default="penna-eval", help="Colab session name (default: penna-eval).")
    parser.add_argument("--engine", choices=SUPPORTED_ENGINES, default="vllm", help="Remote inference server engine (default: vllm).")
    parser.add_argument(
        "--phase",
        choices=SUPPORTED_PHASES,
        default="gate",
        help="Execution phase: gate, quick, coverage (full core + deduped stratified pools), full, single, serve-only.",
    )
    parser.add_argument("--harnesses", default="raw,minimal,penna", help="Comma-separated harnesses for quick/coverage/full/single (default: raw,minimal,penna).")
    parser.add_argument("--gate-harnesses", default="penna", help="Comma-separated harnesses for Phase 0 gate (default: penna).")
    parser.add_argument("--gate-manifest", type=Path, default=DEFAULT_GATE_MANIFEST, help="Path to standard gate manifest JSON.")
    parser.add_argument("--skip-gate", action="store_true", help="Skip Phase 0 gate when running --phase quick or coverage.")
    parser.add_argument("--include-raw-on-tool-tracks", action="store_true", help="Keep tool-less 'raw' baseline on security/harness tracks instead of auto-skipping it.")
    parser.add_argument("--keep-duplicate-axes", action="store_true", help="Keep open_livecodebench when both aa and open tracks are scheduled together.")
    parser.add_argument("--tracks", default="", help="Comma-separated track subset for quick/coverage/full (security,harness,workspace,aa,open).")
    parser.add_argument("--track", default="harness", help="Track name when --phase single.")
    parser.add_argument("--profile", default="quick", choices=("smoke", "quick", "full"), help="Profile when --phase single.")
    parser.add_argument("--tier", type=int, choices=(1, 2, 3), default=None, help="Workspace tier override when --phase single.")
    parser.add_argument("--axes", default="", help="Optional comma-separated axes when --phase single.")
    parser.add_argument("--limit", type=int, default=None, help="Optional per-track task limit.")
    parser.add_argument("--trials", type=int, default=1, help="Trials per task (default: 1).")
    parser.add_argument("--workers", type=int, default=None, help="Parallel workers (default: 4 for vllm, 1 for llamacpp).")
    parser.add_argument("--max-model-len", type=int, default=65536, help="Context length for remote server (default: 65536).")
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.90, help="vLLM GPU memory utilization (default: 0.90).")
    parser.add_argument("--tool-call-parser", default="auto", help="vLLM --tool-call-parser value, 'auto' (qwen4 for Qwen4, hermes otherwise), or 'none'.")
    parser.add_argument("--reasoning-parser", default="auto", help="vLLM --reasoning-parser value, 'auto' (qwen4 for Qwen4, disabled otherwise), or 'none'.")
    parser.add_argument("--trust-remote-code", action="store_true", help="Pass --trust-remote-code to vLLM (auto-enabled for Qwen4 models).")
    parser.add_argument("--vllm-arg", action="append", default=[], help="Extra flag forwarded verbatim to the remote server (repeatable).")
    parser.add_argument("--hf-token-env", default="HF_TOKEN", help="Local env var name to forward as HF_TOKEN into Colab (default: HF_TOKEN).")
    parser.add_argument("--local-port", type=int, default=18000, help="Local tunneled OpenAI port (default: 18000).")
    parser.add_argument("--remote-port", type=int, default=8000, help="Remote server port on Colab VM (default: 8000).")
    parser.add_argument("--results-root", type=Path, default=None, help="Directory root for benchmark outputs.")
    parser.add_argument("--temperature", type=float, default=0.0, help="Pinned sampling temperature (default: 0.0).")
    parser.add_argument("--seed", type=int, default=42, help="Pinned sampling seed (default: 42).")
    parser.add_argument("--task-timeout", type=float, default=300.0, help="Per-task timeout in seconds (default: 300.0).")
    parser.add_argument("--startup-timeout", type=int, default=1200, help="Remote server boot timeout in seconds (default: 1200).")
    parser.add_argument("--identity", type=Path, default=None, help="Optional SSH private key path for colab ssh.")
    parser.add_argument("--keep-session", action="store_true", help="Do not call colab stop on exit (use with caution).")
    parser.add_argument("--reuse-session", action="store_true", help="Reuse an already-provisioned Colab session instead of colab new.")
    parser.add_argument("--no-record-cassette", action="store_true", help="Disable automatic MeteringProxy cassette recording during benchmark steps.")
    parser.add_argument("--dry-run", action="store_true", help="Print the full plan without provisioning a Colab VM or spending Compute Units.")
    parser.add_argument("--bench-arg", action="append", default=[], help="Extra argument forwarded verbatim to benchmarks/run_bench.py (repeatable).")
    return parser


def parse_config(argv: list[str] | None = None) -> ColabBenchConfig:
    """Parse and validate CLI arguments into a ``ColabBenchConfig``."""
    args = build_parser().parse_args(argv)
    served_name = args.served_model_name.strip() or args.model.strip()
    harnesses = parse_csv_tuple(args.harnesses)
    if not harnesses:
        raise ValueError("--harnesses must contain at least one harness name.")
    gate_harnesses = parse_csv_tuple(args.gate_harnesses)
    if not gate_harnesses:
        raise ValueError("--gate-harnesses must contain at least one harness name.")

    tracks = parse_csv_tuple(args.tracks)
    invalid_tracks = [t for t in tracks if t not in FULL_VALID_TRACKS]
    if invalid_tracks:
        raise ValueError(f"Unsupported track(s): {', '.join(invalid_tracks)}. Expected subset of {', '.join(FULL_VALID_TRACKS)}.")

    workers = args.workers if args.workers is not None else (4 if args.engine == "vllm" else 1)
    if workers < 1:
        raise ValueError("--workers must be >= 1.")
    if args.engine == "llamacpp" and workers > 1:
        raise ValueError(
            "llamacpp shares KV cache across slots; pass --workers 1 (or use --engine vllm for multi-worker concurrency)."
        )
    if not (0.1 <= args.gpu_memory_utilization <= 0.98):
        raise ValueError("--gpu-memory-utilization must be between 0.1 and 0.98.")
    if not (1 <= args.local_port <= 65535 and 1 <= args.remote_port <= 65535):
        raise ValueError("--local-port and --remote-port must be valid TCP ports (1..65535).")

    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d_%H%M%S")
    results_root = (
        args.results_root
        if args.results_root is not None
        else REPO_ROOT / "benchmarks" / "results" / f"colab_{stamp}_{sanitize_slug(served_name)}"
    )

    tool_call_parser, reasoning_parser, trust_remote_code = resolve_vllm_server_settings(
        args.model.strip(),
        tool_call_parser=args.tool_call_parser,
        reasoning_parser=args.reasoning_parser,
        trust_remote_code=bool(args.trust_remote_code),
    )

    return ColabBenchConfig(
        model=args.model.strip(),
        served_model_name=served_name,
        gpu=args.gpu,
        high_mem=bool(args.high_mem),
        session=args.session.strip(),
        engine=args.engine,
        phase=args.phase,
        harnesses=harnesses,
        gate_harnesses=gate_harnesses,
        gate_manifest=args.gate_manifest,
        skip_gate=bool(args.skip_gate),
        tracks=tracks,
        single_track=args.track.strip(),
        single_profile=args.profile,
        single_tier=args.tier,
        axes=args.axes.strip(),
        limit=args.limit,
        trials=args.trials,
        workers=workers,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
        tool_call_parser=tool_call_parser,
        reasoning_parser=reasoning_parser,
        trust_remote_code=trust_remote_code,
        extra_server_args=tuple(args.vllm_arg),
        hf_token_env=args.hf_token_env.strip(),
        local_port=args.local_port,
        remote_port=args.remote_port,
        results_root=results_root,
        temperature=args.temperature,
        seed=args.seed,
        task_timeout=args.task_timeout,
        startup_timeout=args.startup_timeout,
        identity=args.identity,
        keep_session=bool(args.keep_session),
        reuse_session=bool(args.reuse_session),
        dry_run=bool(args.dry_run),
        record_cassette=not bool(args.no_record_cassette),
        include_raw_on_tool_tracks=bool(args.include_raw_on_tool_tracks),
        keep_duplicate_axes=bool(args.keep_duplicate_axes),
        extra_bench_args=tuple(args.bench_arg),
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Colab benchmark orchestration."""
    try:
        config = parse_config(argv)
    except ValueError as err:
        print(f"[colab-bench] error: {err}", file=sys.stderr)
        return 2
    try:
        return run_colab_benchmark(config)
    except (FileNotFoundError, RuntimeError, TimeoutError, ValueError) as err:
        print(f"[colab-bench] error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
