# Penna benchmarks

> Traditional Chinese step-by-step guide for running full evaluations on a fresh high-speed test machine: [繁體中文完整執行指南 (README.zh-TW.md)](README.zh-TW.md).

Reproducible, zero-LLM-judge evaluation suite for Penna. Runs default to `--workers 1` for single-slot GPUs and scale to `--workers 2..4` on multi-slot inference servers. Every task enforces out-of-sandbox grading and counts any timeout, crash, non-zero exit, runner error, or grader exception as `FAIL`.

For design rationale and fairness invariants, see [ADR 0009](../docs/adr/0009-zero-mock-e2e-verification-and-harness-lift-benchmarking.md).

## Evaluation tracks

Penna splits evaluation into three tracks so raw model capability, agent engineering overhead, and containerized terminal performance are measured separately.

| Track | Purpose | Datasets and task counts | Runners | Grading |
| --- | --- | --- | --- | --- |
| **AA Public Track** (`--track aa`) | Isolate raw model baseline, bare tool access, and Harness Lift on public reasoning, coding, and instruction-following benchmarks | 570 zero-auth tasks (LiveCodeBench v6 `test6.jsonl` 175, SciCode 65, AIME 2025 30, IFBench 300) or 768 tasks with opt-in GPQA Diamond (198, requires `HF_TOKEN`) | `raw`, `minimal`, `penna` | Deterministic unit tests, exact match, and 58 programmatic IFBench verifiers |
| **Agentic Workspace Track** (`--track workspace`) | Measure coding, data analysis, document retrieval, security (IPI), and tool reliability in a real workspace | `--tier 1` (15), `--tier 2` (59), or `--tier 3` full workspace up to 701 tasks (34 Aider Polyglot Python, 257 InfiAgent-DABench, 10 DABstep dev, 50 numeric FinanceBench, 100 RepoQA Python, 240 BFCL v3 Irrelevance, 4 BFCL GorillaFileSystem, 6 Security IPI) | `penna` vs `mcode`, or `raw,minimal,penna` | Deterministic `pytest` with SHA-256 test integrity, exact numeric match, canary checks |
| **Harbor Terminal-Bench** (`benchmarks/harbor/`) | Measure containerized Linux terminal performance against external peer agents | Stage 1 (15 tasks, `penna` vs `terminus-2`), Stage 2 (89 tasks, full `terminal-bench@2.0`, optional `--agents penna,terminus-2`), plus `--dataset terminal-bench@4.1` and `--dataset terminal-bench-science@0.1` | `penna` vs `terminus-2` (and other Harbor agents) | Container task verifier ([harbor/README.md](harbor/README.md)) |

### Why three runners on the AA public track

- `raw` (Raw Model Baseline). Zero-tool, single-turn direct API call against the same model server. Measures unassisted model performance.
- `minimal` (Minimal Tool Loop). Stripped-down tool loop exposing only basic file read and shell execution. Excludes Penna's system prompt, compaction, loop guard, and context pointers.
- `penna`. Full Penna CLI with web tools disabled, matching the exact model, decoding parameters, and timeout.

The delta `penna - minimal` isolates agent engineering lift. The delta `minimal - raw` isolates bare tool access. The delta `penna - raw` reports end-to-end Harness Lift.

## Disk, hardware, and time budgets

All downloaded datasets, peer tools, run results, Harbor jobs, and `.tar.gz` bundles stay inside git-ignored paths (`benchmarks/.cache/`, `benchmarks/.tools/`, `benchmarks/results/`, `benchmarks/harbor/jobs/`, `benchmarks/*.tar.gz`). Running `setup_env.py --all` downloads about 1.5 GB total into `benchmarks/.cache/` (all 52 DABench CSV tables, 44 numeric FinanceBench SEC PDFs, remaining workspace datasets, AA public datasets, and the 1.05 GB SciCode `test_data.h5` file).

Wall-time numbers below are estimates (not measured runs) assuming a high-speed server with roughly 4,000-token prefill capacity and 300 tok/s decode speed. Actual run time varies with model thinking length and tool turn count.

| Track and setting | Tasks | Runner set | Cache footprint | Estimated time (`--workers 1`) | Estimated time (`--workers 4`) |
| --- | ---: | --- | ---: | --- | --- |
| AA Public Track `--profile quick` (`aa_quick_v1.json`) | 60 (48 + 12 SciCode) | `raw,minimal,penna` (180 runs) | ~130 MB (+1.05 GB `test_data.h5`) | 35 to 65 min | 12 to 22 min |
| AA Public Track `--profile full` (zero-auth) | 570 | `raw,minimal,penna` (1,710 runs) | ~1.2 GB with `test_data.h5` | 5.5 to 10 h | 1.8 to 3.5 h |
| AA Public Track `--profile full` (with GPQA) | 768 | `raw,minimal,penna` (2,304 runs) | ~1.2 GB with `test_data.h5` | 7 to 13 h | 2.3 to 4.5 h |
| Agentic Workspace `--tier 1` | 15 | `penna,mcode` (30 runs) | ~120 MB | 10 to 20 min | 4 to 8 min |
| Agentic Workspace `--tier 2` | 59 | `penna,mcode` (118 runs) | ~120 MB | 35 to 70 min | 12 to 25 min |
| Agentic Workspace `--tier 3` (Full Workspace) | up to 701 | `penna,mcode` (1,402 runs) | ~300 MB (`--full-workspace`) | 6.5 to 12 h | 2 to 4 h |
| Agentic Workspace `--tier 3` (Full Workspace) | up to 701 | `raw,minimal,penna` (2,103 runs) | ~300 MB (`--full-workspace`) | 8 to 15 h | 2.5 to 5 h |
| Harbor Stage 1 (`terminal-bench@2.0`) | 15 | `penna,terminus-2` (30 runs) | 50 to 120 GB Docker images | 40 to 90 min | 15 to 35 min (`--concurrency 4`) |
| Harbor Stage 2 (`terminal-bench@2.0`) | 89 | `penna` (89 runs; or 178 with `terminus-2`) | 50 to 120 GB Docker images | 2.5 to 6 h | 1 to 2.5 h (`--concurrency 4`) |

Quick Profile uses a frozen, seed-pinned stratified manifest committed at `benchmarks/manifests/aa_quick_v1.json` so every contributor evaluates the exact same 60 task IDs.

## Quickstart

### 1. Bootstrap the environment and download all datasets

On a fresh machine after `uv sync --group dev`, run one command to install `benchmarks/requirements.txt`, download all zero-auth datasets including SciCode `test_data.h5` and all `--full-workspace` assets (52 DABench CSVs and 44 numeric FinanceBench PDFs, ~1.5 GB total), install `mcode` when `npm` is present, and run readiness checks:

```bash
uv run python benchmarks/setup_env.py --all
```

To fetch a single track or opt into large downloads individually, pass explicit flags:

```bash
uv run python benchmarks/setup_env.py --install-deps --fetch aa --check
uv run python benchmarks/fetch_datasets.py --track aa --with-scicode-h5
uv run python benchmarks/fetch_datasets.py --track workspace --full-workspace
```

### 2. Optional: enable gated GPQA Diamond

GPQA Diamond (198 tasks) is excluded from the zero-auth default download. Accept the dataset license on Hugging Face, export your token, and rerun fetch:

```bash
# Linux and macOS
export HF_TOKEN=hf_xxxxxxxxxxxxxxxxxxxxxxxxx
uv run python benchmarks/fetch_datasets.py --track aa

# PowerShell
$env:HF_TOKEN = "hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

### 3. Run readiness checks and offline dry-run

Verify installed packages, cached datasets (including DABench CSV and FinanceBench PDF counts), and your live OpenAI-compatible model endpoint:

```bash
uv run python benchmarks/setup_env.py --check \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name
```

Run offline verification (zero live LLM calls) to check dataset loading, sandbox isolation, fairness invariants, all Tier 3 workspace graders, and all 58 IFBench verifiers:

```bash
uv run python benchmarks/run_bench.py --track all --tier 3 --profile full --dry-run
```

### 4. Run full evaluations with concurrency and resume

Replace `--base-url` and `--model` with your OpenAI-compatible model server. Keep `--workers 1` on single-slot servers, or set `--workers 2` to `4` on multi-slot servers (vLLM, SGLang, `llama-server -np 4`).

Track A (AA Public Full, 570 zero-auth tasks or 768 with GPQA Diamond; use `--profile quick` for the 60-task subset):

```bash
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile full \
	--harnesses raw,minimal,penna \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_full_run1
```

Track B (Agentic Workspace Tier 3 Full Workspace, up to 701 tasks; switch `--harnesses penna,mcode` to `raw,minimal,penna` if Node.js is absent):

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 3 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier3_run1
```

For a faster workspace smoke or peer comparison (59 tasks), run `--tier 2`:

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 2 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier2_run1
```

If any Track A or Track B run is interrupted, rerun the exact same command with `--resume` to skip completed tasks and rebuild reports cleanly:

```bash
uv run python benchmarks/run_bench.py \
	--track workspace \
	--tier 3 \
	--harnesses penna,mcode \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/workspace_tier3_run1 \
	--resume
```

To regenerate reports without running tasks, call `--rebuild-report benchmarks/results/<run_name>`.

### Reusing baselines and zero-GPU offline regrading

When iterating on `penna` against the same model and sampling configuration, reuse previously recorded `raw` and `minimal` baselines with `--reuse-from` instead of paying GPU time twice. The runner verifies `model`, `sampling_params`, `timeout_s`, and `web_disabled` fail-closed before importing any record, and logs provenance in `run_meta.json` and `scorecard.md`:

```bash
# Reuse raw and minimal baselines from a previous run; execute only penna live
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile quick \
	--harnesses raw,minimal,penna \
	--reuse-from benchmarks/results/aa_quick_run1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_quick_run2

# Optional: restrict reuse to specific axes (for example, re-run aa_scicode live for all harnesses)
uv run python benchmarks/run_bench.py \
	--track aa \
	--profile quick \
	--harnesses raw,minimal,penna \
	--reuse-from benchmarks/results/aa_quick_run1 \
	--reuse-harnesses raw,minimal \
	--reuse-axes aa_livecodebench,aa_aime25,aa_ifbench \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--temperature 0.0 \
	--seed 42 \
	--max-tokens 16384 \
	--timeout 300 \
	--workers 4 \
	--results-dir benchmarks/results/aa_quick_run2
```

Every runner also snapshots modified sandbox deliverables (`solution.py`, up to 512 KB) to `raw/<harness>__<task_id>.solution.py` before cleanup. After fixing a grader or verifier, re-evaluate an existing result directory offline with zero LLM calls:

```bash
uv run python benchmarks/run_bench.py --regrade benchmarks/results/<run_name>
```

Offline `--regrade` preserves Zero-Trust invariants (timeouts, non-zero exit codes, and harness errors remain `FAIL`), prints all `old -> new` flips, and rewrites `results.json`, `summary.json`, `scorecard.md`, and `chart.svg`. SciCode grading includes a built-in fallback shim for `scicode.compare.cmp` when the external `scicode` package is not installed, so only `h5py`, `numpy`, `scipy`, and `test_data.h5` are required.

Track C (Harbor Terminal-Bench official containers, cross-platform Windows and Linux):

```bash
# Stage 1: 15 tasks, penna vs terminus-2
uv run python benchmarks/harbor/run_harbor.py \
	--stage 1 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 4

# Stage 2: 89 tasks, full terminal-bench@2.0 (add --agents penna,terminus-2 for full head-to-head)
uv run python benchmarks/harbor/run_harbor.py \
	--stage 2 \
	--base-url http://127.0.0.1:8080/v1 \
	--model your-model-name \
	--concurrency 4
```

For additional Harbor datasets (`--dataset terminal-bench@4.1`, `--dataset terminal-bench-science@0.1`), `--no-proxy`, and PowerShell usage, see [harbor/README.md](harbor/README.md).

### 5. Pack results on the test machine and unpack locally

Leave `benchmarks/.cache/` and `benchmarks/.tools/` on the test machine and copy only the result bundle:

```bash
# Compact summary bundles (< 5 MB each: run_meta.json, results.json, summary.json, scorecard.md, chart.svg)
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

| Metric | Meaning | How to interpret |
| --- | --- | --- |
| `Pass@1` | Share of tasks passing strict deterministic grading on a single attempt | Any timeout, crash, runner error, or grader exception counts as `FAIL`. |
| Harness Lift (`Δpp`) | Percentage-point change between runners (`penna - minimal`, `penna - raw`, `minimal - raw`) | Positive `penna - minimal` shows net gain from Penna over bare tool access; negative values flag overhead or loop and prompt bugs. |
| `penna_only_pass` | Tasks passed by `penna` and failed by the baseline | Paired wins. |
| `baseline_only_pass` | Tasks passed by the baseline and failed by `penna` | Paired regressions. Always inspect these even when aggregate `Pass@1` rises. |
| McNemar `p`-value | Exact two-sided McNemar test on discordant pairs (`penna_only_pass` vs `baseline_only_pass`) | Values `< 0.05` indicate a statistically significant win or loss skew. On the 60-task Quick Profile, small deltas typically require `--profile full` for statistical power. |
| `Tokens per Solved Task` | Total prompt and completion tokens consumed divided by solved task count | Catches retry loops that raise pass rate at high token cost. Lower is better at equal `Pass@1`. |
| SciCode Subproblem vs Main Pass Rate | Fraction of individual scientific subproblems passed vs full main problems solved in sequence | Subproblem pass rate shows local coding accuracy; main pass rate shows multi-step reliability under error propagation. |
| Operational telemetry | `Uncached Tok`, `KV Hit %`, `T1 KV %` (Turn-1 cross-task cache hit), turns, tool calls, tool error rate, `Tool Error Samples`, loop and timeout aborts, wall-clock seconds | Separates cross-task Turn-1 prefix reuse (`T1 KV %`) from multi-turn reuse (`KV Hit %`), and surfaces compact tool error details even when `--include-raw` is omitted. |

## Fairness rules

All AA Public Track comparisons enforce four invariants:

1. Hidden tests stay out-of-sandbox. Grader scripts, reference answers, and hidden unit tests are never copied into runner working directories.
2. Web tools are disabled. `WebFetch`, `WebSearch`, and `Browser` are turned off across all runners to avoid leaking published answers.
3. Identical model and runtime envelope. Every runner shares the same `--base-url`, `--model`, decoding parameters, and `--timeout`.
4. Zero-trust scoring. No LLM judges, no skipped failures, and no silent retries outside the runner under test.

## Transparent methodology and Artificial Analysis disclaimer

The AA Public Track is an independent, reproducible subset built from publicly available, deterministically gradable components of [Artificial Analysis](https://artificialanalysis.ai) evaluations. It is **not** Artificial Analysis's composite Intelligence Index and must not be labeled as an equivalent score:

- Proprietary suites excluded: `AA-Briefcase`, `AA-LCR`, `AA-Omniscience`, and `FrontierCode-AA` are closed and cannot be downloaded or executed locally.
- LLM-judged suites excluded: `HLE` (open-ended) and `τ²-Bench` require external judge models and are excluded to preserve zero-LLM-judge deterministic reproducibility.
- Quick Profile is a stratified subset: `benchmarks/manifests/aa_quick_v1.json` selects 60 tasks with a fixed public seed for fast single-GPU iteration. It has higher variance than `--profile full`.

Whenever publishing or comparing results from this directory, cite:

1. Track (`aa`, Agentic Workspace `--tier 1`, `--tier 2`, or `--tier 3`, or Harbor Terminal-Bench stage)
2. Profile and manifest version and seed (`quick` with `aa_quick_v1.json`, or `full`)
3. Exact model identifier, quantization, and server backend
4. Decoding parameters and per-task timeout
5. Runner versions (`penna` git SHA, `minimal`, `mcode`, or `terminus-2`)
