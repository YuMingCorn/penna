# Penna Harbor benchmarks

This directory integrates Penna with [Harbor](https://harborframework.com) (`harbor>=0.30.0`) so you can run containerized terminal, SWE-bench, polyglot, and peer-arena evaluations against `terminus-2`, `mini-swe-agent`, and other Harbor agents on the same pinned model endpoint.

## Files

- `penna_agent.py`: `PennaAgent(BaseInstalledAgent)` adapter. Installs `dist/penna-*.whl` (or an offline `--wheelhouse-dir`) into `/opt/penna-venv` inside each container, runs `penna -p ... --output-format stream-json --mode bypassPermissions --trust`, and records token counts, KV cache hit percentage, and first-turn prompt size in `AgentContext`.
- `run_harbor.py`: Cross-platform launcher for Windows, Linux, and macOS. Supports named presets, `--peer-arena`, `--peer-arena-extended`, `--resource-headroom`, ephemeral `uvx` execution (`--ephemeral-harbor`), `MeteringProxy` host bridging, v2 SHA-256 job bundling, and unified scorecard export (`--export-scorecard`).
- `run_harbor.ps1`: PowerShell wrapper that forwards flags to `run_harbor.py`.
- `host_proxy.py`: `MeteringProxy` host bridge forwarding `0.0.0.0:18080` to a local model server while rewriting `Host`, recording wire-level token/cost JSONL (`--metering-log`), and optionally enforcing pinned sampling parameters.
- `stage1_smoke.yaml` and `stage2_full.yaml`: Static reference configs for Stage 1 and Stage 2.

## Prerequisites

1. Install and start Docker Desktop (Windows or macOS) or Docker Engine (Linux). Reserve 50 to 120 GB of free disk space for task container images.
2. Start an OpenAI-compatible model server (for example on `http://127.0.0.1:8080/v1`).
3. Run Harbor ephemerally via `--ephemeral-harbor` (`uvx --from harbor harbor`, zero venv pollution) or install once with `uv tool install harbor`.

On Linux Docker Engine, `run_harbor.py` injects `host.docker.internal:host-gateway` and detects the Docker bridge gateway IP automatically. If containers still cannot reach localhost, bind your model server to `0.0.0.0` and pass `--base-url http://<host-lan-ip>:8080/v1 --no-proxy`.

## Supported presets and profiles

| Preset (`--preset`) | Harbor dataset | Compact (`smoke`) | Sampled (`quick`) | Full (`full`) | Purpose |
| --- | --- | ---: | ---: | ---: | --- |
| `terminal-bench-4.1` | `terminal-bench@4.1` | 3 | 15 | All tasks | Current Linux terminal operations, debugging, and systems engineering |
| `terminal-bench-2` | `terminal-bench@2.0` | 3 | 15 | 89 | Prior Terminal-Bench 2.0 historical baseline comparison |
| `terminal-bench-science` | `terminal-bench-science@0.1` | 3 | 15 | All tasks | Containerized scientific computing and experiment workflows |
| `swebench-pro` | `swebench-pro` | 3 | 15 | All tasks | Contamination-resistant real-world repository patching (SWE-bench Pro V2) |
| `swebench-live` | `swebench-live` | 3 | 15 | All tasks | Continuously updated GitHub issue resolution |
| `aider-polyglot` | `aider-polyglot` | 3 | 15 | All tasks | Six-language coding suite (Python, Rust, Go, C++, Java, JS) |
| `tau2-bench` | `tau2-bench` | 3 | 15 | All tasks | Full interactive multi-turn domain tool-use benchmark |
| `swebench-lite` / `swebench-verified` | Same name | 3 | 15 | 300 / 500 | Legacy compatibility presets (`swebench-verified` emits a deprecation notice) |

## Run evaluations (Compact, Sampled, and Full scales)

```bash
# Preflight validation: print generated config via harbor --print-config (no containers started)
uv run python benchmarks/harbor/run_harbor.py \
	--preset terminal-bench-4.1 \
	--profile smoke \
	--ephemeral-harbor \
	--dry-run

# 1. Compact subset (smoke = 3 tasks, fast endpoint and Docker verification)
uv run python benchmarks/harbor/run_harbor.py \
	--preset terminal-bench-4.1 \
	--profile smoke \
	--ephemeral-harbor \
	--concurrency 1

# 2. Sampled subset (quick = 15 tasks, Peer Arena head-to-head with wire-level metering)
uv run python benchmarks/harbor/run_harbor.py \
	--preset terminal-bench-4.1 \
	--profile quick \
	--peer-arena \
	--trials 3 \
	--ephemeral-harbor \
	--metering-log benchmarks/harbor/jobs/tb41_arena_proxy.jsonl \
	--concurrency 2

# 3. Full dataset (all tasks in the preset, high statistical power)
uv run python benchmarks/harbor/run_harbor.py \
	--preset swebench-pro \
	--profile full \
	--ephemeral-harbor \
	--concurrency 4

# Other presets (switch --profile between smoke, quick, and full)
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-science --profile smoke --concurrency 1
uv run python benchmarks/harbor/run_harbor.py --preset swebench-live --profile smoke --concurrency 1
uv run python benchmarks/harbor/run_harbor.py --preset aider-polyglot --profile quick --concurrency 2
uv run python benchmarks/harbor/run_harbor.py --preset tau2-bench --profile smoke --concurrency 1
```

On Windows PowerShell:

```powershell
.\benchmarks\harbor\run_harbor.ps1 -Stage 1 -BaseUrl http://127.0.0.1:8080/v1 -Model your-model-name -Concurrency 2 -DryRun
```

## Resource headroom and peer arenas

`run_harbor.py` adds two controls for multi-agent comparisons and container stability:

- `--resource-headroom` (float >= 1.0, default `3.0`) scales the baseline container allocation (2 CPUs, 4096 MB) into Harbor's `environment.override_cpus` and `environment.override_memory_mb` fields to suppress OOM and container-crash infrastructure noise. For example, `3.0` emits `override_cpus: 6` and `override_memory_mb: 12288`. Passing `1.0` omits both overrides.
- `--peer-arena-extended` runs the four-agent arena (`penna`, `opencode`, `mini-swe-agent`, `terminus-2`) when `--agents` is omitted. It extends `--peer-arena` (`penna`, `mini-swe-agent`, `terminus-2`).

```bash
uv run python benchmarks/harbor/run_harbor.py \
	--preset terminal-bench-4.1 \
	--profile quick \
	--peer-arena-extended \
	--resource-headroom 3.0 \
	--ephemeral-harbor \
	--concurrency 2
```

## Export unified scorecards and transport job results

Import any Harbor job (with optional `--proxy-log` wire metering) into Penna's unified `summary.json`, `scorecard.md`, and `chart.svg`:

```bash
uv run python benchmarks/run_bench.py \
	--import-harbor benchmarks/harbor/jobs/<job_name> \
	--proxy-log benchmarks/harbor/jobs/tb41_arena_proxy.jsonl \
	--results-dir benchmarks/results/<job_name>_scorecard
```

Both `run_bench.py --import-harbor` and `run_harbor.py --export-scorecard` call `benchmarks/adapters/harbor_import.py` to detect infrastructure failures. The detector checks exit code `137`, OOM markers, container crashes, image pull or build failures, and environment setup failures. It writes `infra_failure_count`, `infra_failure_rate`, and `infra_noise_warning` to `run_meta.json`. When `infra_failure_rate > 0.01` (1%), `infra_noise_warning` flags the run as potentially contaminated by infrastructure noise.

Pack or unpack a SHA-256-verified v2 `.tar.gz` job archive:

```bash
# On the test machine
uv run python benchmarks/harbor/run_harbor.py --pack benchmarks/harbor/jobs/<job_name>

# On your development machine
uv run python benchmarks/harbor/run_harbor.py --unpack <job_name>.tar.gz
harbor view benchmarks/harbor/jobs
```

## CLI reference (`run_harbor.py`)

| Flag | Description |
| --- | --- |
| `--stage` | Evaluation stage (`1`: 15-task comparison; `2`: full dataset; default `1`) |
| `--agents` | Comma-separated agent list override |
| `--peer-arena` | Run `penna`, `mini-swe-agent`, and `terminus-2` when `--agents` is omitted |
| `--peer-arena-extended` | Run `penna`, `opencode`, `mini-swe-agent`, and `terminus-2` when `--agents` is omitted |
| `--resource-headroom` | Container CPU/memory headroom multiplier (`>= 1.0`, default `3.0`) |
| `--preset` | Named Docker benchmark preset (see table above) |
| `--profile` | Resource-tiered slice: `smoke` (3), `quick` (15), or `full` (all tasks) |
| `--dataset` | Harbor dataset specifier in `name@version` format |
| `--n-tasks` | Override task count (`0` means all tasks) |
| `--trials` | Attempts/trials per task (maps to Harbor `n_attempts`, default `1`) |
| `--config` | Path to local benchmark config JSON |
| `--base-url` | Host model server base URL |
| `--model` | Model ID (adds `openai/` prefix if missing) |
| `--api-key` | API key forwarded to Harbor agents |
| `--concurrency` | Harbor `n_concurrent_trials` |
| `--temperature` | Optional pinned sampling temperature |
| `--top-p` | Optional pinned `top_p` |
| `--max-tokens` | Optional pinned `max_tokens` |
| `--seed` | Optional pinned RNG seed |
| `--sampling-json` | Optional JSON object of pinned sampling parameters |
| `--allow-web` | Allow web/browser tools inside Penna containers |
| `--metering-log` | JSONL output path for `MeteringProxy` wire-level call logging |
| `--wheelhouse-dir` | Host wheelhouse directory uploaded to containers for offline installs |
| `--ephemeral-harbor` | Invoke Harbor via `uvx --from harbor harbor` |
| `--proxy-port` | Localhost-to-Docker proxy listen port (default `18080`) |
| `--no-proxy` | Skip `host_proxy.py` and pass `--base-url` directly to containers |
| `--skip-wheel-build` | Reuse existing `dist/penna-*.whl` instead of running `uv build --wheel` |
| `--job-name` | Explicit Harbor `job_name` override |
| `--job-dir` | Harbor job directory path used with `--export-scorecard` |
| `--export-scorecard` | Export a Harbor job into unified `run_meta.json` + `results.json` |
| `--dry-run` | Render runtime YAML and validate via `harbor run --print-config` |
| `--pack` | Pack a Harbor job directory into a SHA-256-verified v2 `.tar.gz` archive |
| `--unpack` | Unpack and SHA-256 verify a Harbor `.tar.gz` bundle |
| `--bundle-out` | Optional output archive path for `--pack` |
| `--dest-dir` | Optional destination root directory for `--unpack` |
