# Penna Harbor Benchmark Setup (Terminal-Bench 2.0 / 4.1)

This directory integrates **Penna** with [Harbor](https://harborframework.com) (`harbor==0.30.0+`) so you can run apples-to-apples **same-model, different-harness** evaluations against `terminus-2`, `opencode`, `codex`, `claude-code`, etc.

## Files
- `penna_agent.py` — `PennaAgent(BaseInstalledAgent)` adapter (installs local `dist/penna-*.whl` into `/opt/penna-venv` inside each container, runs `penna -p ... --output-format stream-json --mode bypassPermissions`, parses token usage, KV cache hit %, and first-turn prompt tax into `AgentContext`).
- `stage1_smoke.yaml` — **Stage 1 (15 tasks)**: `Penna` vs `Terminus-2` on `terminal-bench@2.0` (`n_concurrent_trials: 1`).
- `stage2_full.yaml` — **Stage 2 (89 tasks)**: Full `terminal-bench@2.0` evaluation for `Penna` (`n_concurrent_trials: 1`).
- `run_harbor.ps1` — One-command launcher that checks Docker, builds `dist/penna-*.whl`, and invokes Harbor.

## Prerequisites
1. **Install & start Docker Desktop** (WSL2 backend; reserve 50–120 GB free disk space for task images).
2. **Bind your local model server to `0.0.0.0:8080`** so Docker containers can reach it via `http://host.docker.internal:8080/v1`.
3. `harbor` CLI is already installed via `uv tool install harbor`.

## Usage
```powershell
# Verify resolved config (no containers launched)
.\benchmarks\harbor\run_harbor.ps1 -Stage 1 -DryRun

# Stage 1: 15-task head-to-head (Penna vs Terminus-2)
.\benchmarks\harbor\run_harbor.ps1 -Stage 1

# Stage 2: Full 89-task Terminal-Bench 2.0 run
.\benchmarks\harbor\run_harbor.ps1 -Stage 2

# Inspect trajectories, pass rates, and token usage
harbor view benchmarks/harbor/jobs
```
