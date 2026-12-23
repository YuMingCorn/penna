# Penna Harbor benchmarks

This directory integrates Penna with [Harbor](https://harborframework.com) (`harbor>=0.30.0`) so you can run containerized terminal evaluations against `terminus-2` and other Harbor agents on the same model endpoint.

## Files

- `penna_agent.py`: `PennaAgent(BaseInstalledAgent)` adapter. Installs `dist/penna-*.whl` into `/opt/penna-venv` inside each container, runs `penna -p ... --output-format stream-json --mode bypassPermissions --trust`, and records token counts, KV cache hit percentage, and first-turn prompt size in `AgentContext`.
- `run_harbor.py`: Cross-platform launcher for Windows and Linux. Generates a runtime Harbor YAML config from CLI flags, builds `dist/penna-*.whl`, starts `host_proxy.py` when pointing at a localhost server, runs Harbor, and packs or unpacks job archives with SHA-256 verification.
- `run_harbor.ps1`: PowerShell wrapper that forwards flags to `run_harbor.py`.
- `host_proxy.py`: Lightweight HTTP proxy that forwards `0.0.0.0:18080` to a local model server while rewriting the `Host` header.
- `stage1_smoke.yaml` and `stage2_full.yaml`: Static reference configs for Stage 1 (15 tasks, `penna` vs `terminus-2`) and Stage 2 (89 tasks, `penna`).

## Prerequisites

1. Install and start Docker Desktop (Windows or macOS) or Docker Engine (Linux). Reserve 50 to 120 GB of free disk space for task container images.
2. Start an OpenAI-compatible model server (for example on `http://127.0.0.1:8080/v1`).
3. Install the `harbor` CLI with `uv tool install harbor`. If `harbor` is missing when you run `run_harbor.py`, the script installs it automatically via `uv tool install harbor`.

On Linux Docker Engine, containers might not resolve `host.docker.internal` by default. Bind your model server to `0.0.0.0` and pass `--base-url http://<host-lan-ip>:8080/v1 --no-proxy`.

## Run evaluations

Use `run_harbor.py` on Windows, Linux, and macOS:

```bash
# Dry-run: print generated config and validate via harbor --print-config (no containers started)
uv run python benchmarks/harbor/run_harbor.py \
	--stage 1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 1 \
	--dry-run

# Stage 1: 15-task head-to-head (Penna vs Terminus-2 on terminal-bench@2.0)
uv run python benchmarks/harbor/run_harbor.py \
	--stage 1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 2

# Stage 2: Full 89-task terminal-bench@2.0 run for Penna
uv run python benchmarks/harbor/run_harbor.py \
	--stage 2 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 4
```

To run a different Harbor dataset, pass `--dataset` in `name@version` format:

```bash
# Terminal-Bench 4.1
uv run python benchmarks/harbor/run_harbor.py \
	--stage 2 \
	--dataset terminal-bench@4.1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 4

# Terminal-Bench Science 0.1
uv run python benchmarks/harbor/run_harbor.py \
	--stage 2 \
	--dataset terminal-bench-science@0.1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 4
```

On Windows PowerShell, you can also call the wrapper script:

```powershell
.\benchmarks\harbor\run_harbor.ps1 -Stage 1 -BaseUrl http://127.0.0.1:8080/v1 -Model your-model-name -Concurrency 2 -DryRun
.\benchmarks\harbor\run_harbor.ps1 -Stage 1 -BaseUrl http://127.0.0.1:8080/v1 -Model your-model-name -Concurrency 2
.\benchmarks\harbor\run_harbor.ps1 -Stage 2 -Dataset terminal-bench@2.0 -BaseUrl http://127.0.0.1:8080/v1 -Model your-model-name -Concurrency 4
```

## Inspect and transport job results

Inspect local trajectories and pass rates with Harbor:

```bash
harbor view benchmarks/harbor/jobs
```

To move a completed job from a remote test machine back to your development machine, pack it into a SHA-256-verified `.tar.gz` archive:

```bash
# On the test machine
uv run python benchmarks/harbor/run_harbor.py --pack benchmarks/harbor/jobs/<job_name>

# On your development machine
uv run python benchmarks/harbor/run_harbor.py --unpack <job_name>.tar.gz
harbor view benchmarks/harbor/jobs
```
