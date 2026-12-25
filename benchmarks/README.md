# Penna benchmarks

[繁體中文](README.zh-TW.md)

Reproducible evaluation suite for Penna with zero LLM judges. Runs default to `--workers 1` for single-slot GPUs and scale to `--workers 2` through `4` on multi-slot inference servers. Every task grades outside the runner sandbox and records any timeout, crash, non-zero exit, runner error, or grader exception as `FAIL`.

## Evaluation tracks

Evaluation splits into three tracks so unassisted model accuracy, tool overhead, and containerized Linux terminal performance are measured separately.

| Track | Purpose | Datasets and task counts | Runners | Grading |
| --- | --- | --- | --- | --- |
| AA Public Track (`--track aa`) | Isolate raw model baseline, bare tool access, and Harness Lift on public reasoning, coding, and instruction-following benchmarks | 570 zero-auth tasks (LiveCodeBench v6 `test6.jsonl` 175, SciCode 65, AIME 2025 30, IFBench 300), or 768 tasks with opt-in GPQA Diamond (198, requires `HF_TOKEN`) | `raw`, `minimal`, `penna` | Deterministic unit tests, exact match, and 58 programmatic IFBench verifiers |
| Agentic Workspace Track (`--track workspace`) | Measure coding, data analysis, document retrieval, indirect prompt injection defense, and tool reliability in a workspace | `--tier 1` (15), `--tier 2` (59), or `--tier 3` up to 701 tasks (34 Aider Polyglot Python, 257 InfiAgent-DABench, 10 DABstep dev, 50 numeric FinanceBench, 100 RepoQA Python, 240 BFCL v3 Irrelevance, 4 BFCL GorillaFileSystem, 6 Security IPI) | `penna,mcode` or `raw,minimal,penna` | Deterministic `pytest` with SHA-256 test integrity, exact numeric match, and canary checks |
| Harness Ablation & Memory Track (`--track harness`) | Isolate compaction retention, cross-session memory lift, subagent/worktree collaboration, and open-source LoCoMo recall | `smoke`: 10 tasks / `quick`: 28 tasks / `full`: 116 tasks (6 compaction + 6 memory + 4 subagent + LoCoMo) | `minimal`, `penna_no_memory`, `penna_no_compact`, `penna_compact_stress`, `penna_no_subagent`, `penna_no_guard`, `penna` | Out-of-sandbox `pytest`, exact JSON/numeric checks, and deterministic LoCoMo Token-F1 / EM |
| Open-Source Model Track (`--track open`) | Zero-paywall standard suites reported by open-weights models without Docker | `smoke` (~17 tasks) / `quick` (~68 tasks) / `full` (~510 tasks): LiveCodeBench v6, BFCL v4 Memory (155), BFCL v4 Irrelevance, Sierra `tau-bench` retail+airline | `minimal`, `penna` (or any ablation runner) | Deterministic unit tests, BFCL ground-truth match/F1, and official `tau-bench` DB-state SHA-256 hash |
| Memory Recall Gate (`eval_memory_recall.py`) | Zero-GPU / live-LLM recall precision, recall, F1, and false-positive gate over bilingual memory corpus | 48 bilingual memory files, 60 queries (45 dev / 15 heldout across 8 categories) | `keyword` (zero-GPU) or `llm` | Exact gold-set Precision, Recall, Micro/Macro F1, Exact Match |
| Harbor Docker Track (`benchmarks/harbor/`) | Measure containerized Linux terminal & SWE-bench tasks with compute-tiered Docker slicing | `--preset terminal-bench-2 \| swebench-lite \| swebench-verified` × `--profile smoke (3) \| quick (15) \| full (all)` | `penna`, `terminus-2`, and other Harbor agents | Container task verifier ([harbor/README.md](harbor/README.md)) |

### Why three runners run on the AA Public Track

- `raw` sends one zero-tool API call directly to the same model server to measure unassisted model performance.
- `minimal` runs a bare tool loop exposing only file read and shell execution, without Penna's system prompt, compaction, loop guard, or context pointers.
- `penna` runs the Penna CLI with web tools disabled, matching the exact model, decoding parameters, and timeout.

The delta `penna - minimal` isolates agent engineering lift, `minimal - raw` isolates bare tool access, and `penna - raw` measures end-to-end Harness Lift.

## Disk, hardware, and time budgets

Downloaded datasets, peer tools, local config, run results, Harbor jobs, and `.tar.gz` bundles live in git-ignored paths (`benchmarks/.cache/`, `benchmarks/.tools/`, `benchmarks/bench.local.json`, `benchmarks/results/`, `benchmarks/harbor/jobs/`, `benchmarks/*.tar.gz`). Running `setup_env.py --all` downloads about 1.5 GB into `benchmarks/.cache/`, covering all 52 DABench CSV files, 44 numeric FinanceBench SEC PDFs, remaining workspace datasets, AA public datasets, and the 1.05 GB SciCode `test_data.h5` file.

Wall-time numbers below are estimates for a server with roughly 4,000-token prefill capacity and 300 tok/s decode speed. Actual duration depends on thinking length and tool turn count.

| Track and setting | Tasks | Runner set | Cache footprint | Estimated time (`--workers 1`) | Estimated time (`--workers 4`) |
| --- | ---: | --- | ---: | --- | --- |
| AA Public `--profile quick` (`aa_quick_v1.json`) | 60 (48 + 12 SciCode) | `raw,minimal,penna` (180 runs) | ~130 MB (+1.05 GB `test_data.h5`) | 35 to 65 min | 12 to 22 min |
| AA Public `--profile full` (zero-auth) | 570 | `raw,minimal,penna` (1,710 runs) | ~1.2 GB with `test_data.h5` | 5.5 to 10 h | 1.8 to 3.5 h |
| AA Public `--profile full` (with GPQA) | 768 | `raw,minimal,penna` (2,304 runs) | ~1.2 GB with `test_data.h5` | 7 to 13 h | 2.3 to 4.5 h |
| Agentic Workspace `--tier 1` | 15 | `penna,mcode` (30 runs) | ~120 MB | 10 to 20 min | 4 to 8 min |
| Agentic Workspace `--tier 2` | 59 | `penna,mcode` (118 runs) | ~120 MB | 35 to 70 min | 12 to 25 min |
| Agentic Workspace `--tier 3` | up to 701 | `penna,mcode` (1,402 runs) | ~300 MB (`--full-workspace`) | 6.5 to 12 h | 2 to 4 h |
| Agentic Workspace `--tier 3` | up to 701 | `raw,minimal,penna` (2,103 runs) | ~300 MB (`--full-workspace`) | 8 to 15 h | 2.5 to 5 h |
| Harbor Stage 1 (`terminal-bench@2.0`) | 15 | `penna,terminus-2` (30 runs) | 50 to 120 GB Docker images | 40 to 90 min | 15 to 35 min (`--concurrency 4`) |
| Harbor Stage 2 (`terminal-bench@2.0`) | 89 | `penna` (89 runs, or 178 with `terminus-2`) | 50 to 120 GB Docker images | 2.5 to 6 h | 1 to 2.5 h (`--concurrency 4`) |

Quick Profile uses the frozen, seed-pinned manifest committed at `benchmarks/manifests/aa_quick_v1.json` so every contributor evaluates the exact same 60 task IDs.

## Step 1. Install environment and datasets

Verify `git`, `uv`, and Python 3.11+ are installed, then run `uv sync --group dev`. Install Node.js 18+ if you plan to compare against `mcode`, and Docker if you plan to run Harbor.

Bootstrap grading packages (`benchmarks/requirements.txt`), zero-auth datasets including SciCode `test_data.h5` and `--full-workspace` files, optional `mcode`, and readiness checks with one command:

```bash
uv run python benchmarks/setup_env.py --all
```

To fetch tracks individually instead of running `--all`, pass explicit flags:

```bash
uv run python benchmarks/setup_env.py --install-deps --fetch aa --check
uv run python benchmarks/fetch_datasets.py --track aa --with-scicode-h5
uv run python benchmarks/fetch_datasets.py --track workspace --full-workspace
```

### Optional GPQA Diamond dataset

GPQA Diamond (198 tasks) requires accepting the `Idavidrein/gpqa` license on Hugging Face. Export `HF_TOKEN` and rerun the AA fetch:

```bash
# Linux and macOS
export HF_TOKEN=hf_xxxxxxxxxxxxxxxxxxxxxxxxx
uv run python benchmarks/fetch_datasets.py --track aa

# Windows PowerShell
$env:HF_TOKEN = "hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

## Step 2. Configure model and sampling parameters once

Save your endpoint, model ID, decoding parameters, timeout, and concurrency defaults once to the git-ignored file `benchmarks/bench.local.json`. After saving, `setup_env.py`, `run_bench.py`, and `benchmarks/harbor/run_harbor.py` load those defaults automatically without repeating model flags on every command.

```bash
uv run python benchmarks/setup_env.py --save-config \
  --base-url http://127.0.0.1:8080/v1 \
  --model your-model-name \
  --temperature 0.0 \
  --seed 42 \
  --max-tokens 16384 \
  --task-timeout 300 \
  --workers 4 \
  --concurrency 4
```

Include `--api-key <key>` if your endpoint requires authentication, and `--top-p <float>` if you want to lock nucleus sampling. Keep `--workers 1` and `--concurrency 1` on single-slot servers, or set `2` to `4` on multi-slot servers (vLLM, SGLang, `llama-server -np 4`).

Inspect or clear saved settings at any time (`--show-config` masks `api_key`):

```bash
uv run python benchmarks/setup_env.py --show-config
uv run python benchmarks/setup_env.py --reset-config
```

### Parameter precedence and environment variables

All three benchmark CLIs resolve parameters in this order, from highest priority to lowest:

1. Explicit CLI flag passed on the command line (overrides everything for that single run).
2. `BENCH_*` environment variable (plus `OPENAI_API_KEY` fallback for `api_key`).
3. Saved JSON file (`--config <path>`, else `BENCH_CONFIG`, else `benchmarks/bench.local.json`).
4. Built-in default.

| Config key | CLI flag (`setup_env.py` / runners) | Environment variable | Default |
| --- | --- | --- | --- |
| `base_url` | `--base-url` | `BENCH_BASE_URL` | `http://127.0.0.1:8080/v1` |
| `model` | `--model` | `BENCH_MODEL` | `qwen4-35b-a3b-compact` |
| `api_key` | `--api-key` | `BENCH_API_KEY`, `OPENAI_API_KEY` | `local` |
| `temperature` | `--temperature` | `BENCH_TEMPERATURE` | Unset |
| `top_p` | `--top-p` | `BENCH_TOP_P` | Unset |
| `max_tokens` | `--max-tokens` | `BENCH_MAX_TOKENS` | Unset |
| `seed` | `--seed` | `BENCH_SEED` | Unset |
| `timeout` | `--task-timeout` (`setup_env.py`), `--timeout` (`run_bench.py`) | `BENCH_TIMEOUT` | `300` |
| `workers` | `--workers` | `BENCH_WORKERS` | `1` |
| `concurrency` | `--concurrency` | `BENCH_CONCURRENCY` | `1` |

Pass `--config <path>` (or set `BENCH_CONFIG`) to maintain separate profiles for different servers or models.

## Step 3. Verify readiness and offline dry-run

Run readiness checks against installed packages, cached datasets (including `52/52 CSVs` and `44/44 numeric PDFs`), and your saved model endpoint:

```bash
uv run python benchmarks/setup_env.py --check
```

Run an offline dry-run with zero LLM requests to verify dataset loading, sandbox isolation, fairness invariants, all Tier 3 graders, and all 58 IFBench verifiers:

```bash
uv run python benchmarks/run_bench.py --track all --tier 3 --profile full --dry-run
```

## Step 4. Run evaluations

Every command below reads `base_url`, `model`, `api_key`, sampling parameters, `timeout`, `workers`, and `concurrency` from Step 2. Pass any flag inline when you want to override one value for a single run.

### Track A (AA Public Track)

Run the 570-task zero-auth suite (768 tasks with GPQA Diamond) or the 60-task `--profile quick` subset:

```bash
uv run python benchmarks/run_bench.py --track aa --profile full --results-dir benchmarks/results/aa_full_run1
uv run python benchmarks/run_bench.py --track aa --profile quick --results-dir benchmarks/results/aa_quick_run1
```

### Track B (Agentic Workspace)

Run `--tier 3` (up to 701 tasks) or `--tier 2` (59 tasks). Replace `--harnesses penna,mcode` with `--harnesses raw,minimal,penna` when Node.js is absent:

```bash
uv run python benchmarks/run_bench.py --track workspace --tier 3 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier3_run1
uv run python benchmarks/run_bench.py --track workspace --tier 2 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier2_run1
```

### Resource-tiered dataset downloads (`smoke` / `compact` / `full` / `--datasets`)

Adjust disk footprint and task counts to match your GPU & storage budget:

```bash
# Minimal smoke footprint (~5-15 MB, skips 128 MB LiveCodeBench & 1 GB SciCode H5)
uv run python benchmarks/fetch_datasets.py --track open --size smoke

# Balanced 4090 footprint (~180 MB: BFCL v4 + tau-bench retail/airline + SWE-bench 30/30 + LiveCodeBench + LoCoMo)
uv run python benchmarks/fetch_datasets.py --track open --size compact

# Partial / selective dataset download
uv run python benchmarks/fetch_datasets.py --datasets bfcl_v4,tau_bench,swebench_lite --size compact

# Full open-source + workspace coverage
uv run python benchmarks/fetch_datasets.py --track all --size full
```

### Track D (Harness Ablation: Compaction, Memory, Subagent Collab & LoCoMo)

```bash
# Zero-GPU memory recall gate (< 1s) and optional live-LLM mode
uv run python benchmarks/eval_memory_recall.py --mode keyword
uv run python benchmarks/eval_memory_recall.py --mode llm

# Dry-run self-verification (smoke = 10 tasks, quick = 28 tasks, full = 116 tasks)
uv run python benchmarks/run_bench.py --track harness --profile smoke --dry-run

# Subagent collaboration ablation (Subagents ON vs OFF)
uv run python benchmarks/run_bench.py --track harness --axes subagent_collab \
  --harnesses penna_no_subagent,penna --workers 1 --results-dir benchmarks/results/harness_subagent_r1

# Compaction ablation (12k stress vs uncompressed vs minimal)
uv run python benchmarks/run_bench.py --track harness --axes compaction_retention \
  --harnesses minimal,penna_no_compact,penna_compact_stress,penna \
  --workers 1 --results-dir benchmarks/results/harness_compact_r1

# Cross-session persistent memory + LoCoMo ablation (Memory ON vs OFF)
uv run python benchmarks/run_bench.py --track harness --axes memory_cross_session,open_memory_locomo \
  --harnesses penna_no_memory,penna --workers 1 --results-dir benchmarks/results/harness_memory_r1
```

### Track E (Open-Source Model Suite: LiveCodeBench, BFCL v4, tau-bench, SWE-bench)

```bash
# Non-Docker open-source suite (smoke / quick / full)
uv run python benchmarks/run_bench.py --track open --profile smoke --dry-run
uv run python benchmarks/run_bench.py --track open --profile quick --harnesses minimal,penna --workers 1

# Containerized Terminal-Bench 2.0 & SWE-bench Lite / Verified (resource-tiered Docker slicing)
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-2 --profile smoke --concurrency 1
uv run python benchmarks/harbor/run_harbor.py --preset swebench-lite --profile smoke --concurrency 1
uv run python benchmarks/harbor/run_harbor.py --preset swebench-verified --profile quick --concurrency 1
```

### Track C (Harbor Terminal-Bench)

Docker must be running with 50 to 120 GB of free disk space for task images. On Linux hosts where containers cannot resolve `host.docker.internal`, bind your model server to `0.0.0.0` and pass `--base-url http://<host-lan-ip>:8080/v1 --no-proxy`.

```bash
# Validate generated Harbor YAML without launching containers
uv run python benchmarks/harbor/run_harbor.py --stage 1 --dry-run

# Stage 1 (15 tasks, penna and terminus-2)
uv run python benchmarks/harbor/run_harbor.py --stage 1

# Stage 2 (89 tasks, full terminal-bench@2.0; add --agents penna,terminus-2 for head-to-head)
uv run python benchmarks/harbor/run_harbor.py --stage 2
```

For `--dataset terminal-bench@4.1`, `--dataset terminal-bench-science@0.1`, and PowerShell usage, see [harbor/README.md](harbor/README.md).

### Resume, baseline reuse, and offline regrading

If a Track A or Track B run stops mid-way, append `--resume` with the same `--results-dir` to skip completed tasks and rebuild reports:

```bash
uv run python benchmarks/run_bench.py --track workspace --tier 3 --harnesses penna,mcode --results-dir benchmarks/results/workspace_tier3_run1 --resume
```

When iterating on `penna` under the exact same model, sampling parameters, and timeout, import prior `raw` and `minimal` records with `--reuse-from` so only `penna` executes live. The runner checks `model`, `sampling_params`, `timeout_s`, and `web_disabled` fail-closed before importing any record, and records provenance in `run_meta.json` and `scorecard.md`:

```bash
# Reuse raw and minimal baselines and run only penna live
uv run python benchmarks/run_bench.py --track aa --profile quick --reuse-from benchmarks/results/aa_quick_run1 --results-dir benchmarks/results/aa_quick_run2

# Optional: restrict reuse to specific axes (for example, re-run aa_scicode live for all runners)
uv run python benchmarks/run_bench.py --track aa --profile quick --reuse-from benchmarks/results/aa_quick_run1 --reuse-harnesses raw,minimal --reuse-axes aa_livecodebench,aa_aime25,aa_ifbench --results-dir benchmarks/results/aa_quick_run2
```

Every runner snapshots modified `solution.py` files (up to 512 KB) to `raw/<harness>__<task_id>.solution.py` before deleting its temporary sandbox. After fixing a grader or verifier, re-evaluate an existing result directory offline with zero LLM calls:

```bash
uv run python benchmarks/run_bench.py --regrade benchmarks/results/<run_name>
```

Offline `--regrade` keeps timeouts, non-zero exit codes, and runner errors as `FAIL`, prints every `old -> new` verdict flip, and rewrites `results.json`, `summary.json`, `scorecard.md`, and `chart.svg`. SciCode grading includes a fallback shim for `scicode.compare.cmp` when the external `scicode` package is absent, so only `h5py`, `numpy`, `scipy`, and `test_data.h5` are required. To regenerate reports without regrading, run `--rebuild-report benchmarks/results/<run_name>`.

## Step 5. Pack and unpack portable bundles

Leave `benchmarks/.cache/` and `benchmarks/.tools/` on the test machine and transfer only the result archive:

```bash
# Compact bundle (< 5 MB: run_meta.json, results.json, summary.json, scorecard.md, chart.svg)
uv run python benchmarks/run_bench.py --pack benchmarks/results/aa_full_run1
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1

# Full bundle including per-task raw/*.stream.jsonl and trace.jsonl logs
uv run python benchmarks/run_bench.py --pack benchmarks/results/workspace_tier3_run1 --include-raw

# Harbor job bundle
uv run python benchmarks/harbor/run_harbor.py --pack benchmarks/harbor/jobs/<job_name>

# On your development machine: extract and verify SHA-256 checksums
uv run python benchmarks/run_bench.py --unpack aa_full_run1.tar.gz
uv run python benchmarks/run_bench.py --unpack workspace_tier3_run1.tar.gz
uv run python benchmarks/harbor/run_harbor.py --unpack <job_name>.tar.gz
```

## Reading the scorecard

Each run writes `run_meta.json`, `results.json`, `summary.json`, `scorecard.md`, `chart.svg`, and per-task raw logs under `benchmarks/results/<run_name>/`.

| Metric | Definition | Interpretation |
| --- | --- | --- |
| `Pass@1` | Share of tasks passing deterministic grading on one attempt | Any timeout, crash, runner error, or grader exception counts as `FAIL`. |
| Harness Lift (`Δpp`) | Percentage-point delta between runners (`penna - minimal`, `penna - raw`, `minimal - raw`) | Positive `penna - minimal` shows net gain over bare tool access. Negative values point to prompt, context, or loop overhead. |
| `penna_only_pass`, `baseline_only_pass` | Discordant paired outcomes where only one runner passed | Inspect `baseline_only_pass` regressions even when overall `Pass@1` rises. |
| McNemar `p`-value | Exact two-sided McNemar test on discordant pairs | Values under `0.05` mark a statistically significant skew. Small deltas on the 60-task Quick Profile require `--profile full`. |
| `Tokens per Solved Task` | Total prompt and completion tokens divided by solved tasks | Flags retry loops that raise pass rate at high token cost. Lower is better at equal `Pass@1`. |
| `Uncached Tok`, `KV Hit %`, `T1 KV %` | Uncached prompt tokens, overall prefix cache hit rate, and Turn-1 cross-task cache hit rate | `T1 KV %` isolates cross-task prefix reuse so multi-turn cache hits do not mask a 0% Turn-1 cold miss. |
| `Tool Error Samples` | Up to 5 single-line (160-char) tool error summaries per task | Exposes tool failure reasons in `results.json` and `scorecard.md` without unpacking `raw/`. |
| SciCode Subproblem and Main Pass Rate | Individual subproblem pass rate and full sequential main problem pass rate | Subproblem rate tracks single-step coding accuracy. Main rate tracks multi-step stability under error propagation. |

## Fairness rules and Artificial Analysis scope

All comparisons enforce four invariants:

1. Hidden tests, reference answers, and grader scripts stay outside runner working directories.
2. `WebFetch`, `WebSearch`, and `Browser` are disabled across all runners.
3. Every runner shares the same `base_url`, `model`, decoding parameters, and `timeout`.
4. No LLM judges, skipped failures, or silent retries occur outside the runner under test.

The AA Public Track uses only publicly downloadable, deterministically gradable tasks from [Artificial Analysis](https://artificialanalysis.ai) component suites. It is not Artificial Analysis's composite Intelligence Index and must not be reported as an equivalent score:

- Closed suites (`AA-Briefcase`, `AA-LCR`, `AA-Omniscience`, `FrontierCode-AA`) are excluded.
- LLM-judged suites (`HLE`, `τ²-Bench`) are excluded.
- Quick Profile (`benchmarks/manifests/aa_quick_v1.json`) is a 60-task stratified subset with higher variance than `--profile full`.

When publishing or comparing numbers from this directory, record the track and tier or profile, manifest version, exact model ID and quantization, server backend, decoding parameters, timeout, and runner git SHAs or versions.
