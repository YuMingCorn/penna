# Penna Benchmarks

Reproducible, zero-LLM-judge evaluation suite for Penna. Every task executes sequentially (1-slot GPU safe), enforces strict out-of-sandbox grading, and treats any timeout, crash, non-zero exit, harness error, or grader exception as `FAIL`.

For design rationale and fairness invariants, see [ADR 0016](../docs/adr/0016-test-pyramid-inversion-and-live-harness-benchmarking.md) and [ADR 0026](../docs/adr/0026-open-benchmark-aa-public-track-and-harness-lift.md).

## Evaluation Tracks

Penna maintains three complementary tracks so model capability, harness engineering, and end-to-end agent behavior are measured separately.

| Track | Purpose | Datasets / Suite | Runners | Grading |
| --- | --- | --- | --- | --- |
| **AA Public Track** (`--track aa`) | Isolate **Raw Model Baseline**, bare tool access, and **Harness Lift** on public reasoning/coding/IF benchmarks | LiveCodeBench v6 (`test6.jsonl`), SciCode (sequential subproblems), AIME 2025, IFBench; opt-in GPQA Diamond (`HF_TOKEN`) | `raw` → `minimal` → `penna` | Deterministic (unit tests, exact match, programmatic constraints) |
| **Agentic Workspace Track** (`--tier 1` / `--tier 2`) | **Peer Harness Comparison** across coding, data analysis, retrieval, security (IPI), and tool reliability | Aider Polyglot Python, InfiAgent-DABench, DABstep `dev`, RepoQA, FinanceBench PDFs, BFCL v3, workspace IPI checks | `penna` vs `mcode` | Deterministic (pytest + SHA-256 integrity, exact values, canary checks) |
| **Harbor Terminal-Bench** (`benchmarks/harbor/`) | Containerized Linux terminal benchmarks against external peer harnesses | `terminal-bench@2.0` (Stage 1: 15 tasks, Stage 2: 89 tasks) | `penna` vs `Terminus-2` (and other Harbor agents) | Container task verifier ([harbor/README.md](harbor/README.md)) |

### Why Three Runners on the AA Public Track?

- **`raw`** (**Raw Model Baseline**): Zero-tool, single-turn direct API call against the same **Model Node**. Measures unassisted model performance.
- **`minimal`** (**Minimal Tool Loop**): Stripped-down tool loop exposing only basic file read and shell execution. No Penna system prompt, compaction, loop guard, or context pointers. Isolates bare execution feedback from harness engineering.
- **`penna`**: Full production harness with web tools disabled, matching the exact model, decoding parameters, and timeout.

The difference `penna - minimal` isolates harness engineering overhead and lift; `minimal - raw` isolates bare tool access; `penna - raw` reports total end-to-end **Harness Lift**.

## Disk, Hardware, and Time Budgets

All downloaded datasets, peer tools, and run artifacts stay under `.gitignore`d directories (`benchmarks/.cache/`, `benchmarks/.tools/`, `benchmarks/results/`).

| Track & Profile | Tasks | Cache Size | Hardware Requirement | Typical Wall Time (1 GPU, 1 slot) |
| --- | ---: | ---: | --- | --- |
| AA Public Track `--profile quick` (`aa_quick_v1.json`) | 60 (48 zero-extra + 12 SciCode with `test_data.h5`) | ~130 MB (+1.0 GB optional SciCode `test_data.h5`) | Single GPU serving OpenAI-compatible API | 60–120 min |
| AA Public Track `--profile full` | All cached | ~130 MB (+ optional SciCode `test_data.h5` / GPQA) | Single GPU (overnight) or multi-slot server | Several hours (model-dependent) |
| Agentic Workspace `--tier 1` | 15 | ~120 MB | Single GPU serving OpenAI-compatible API | ~30–60 min (`penna` + `mcode`) |
| Agentic Workspace `--tier 2` | 59 | ~120 MB | Single GPU (overnight) | Multi-hour |
| Harbor Terminal-Bench Stage 1 / Stage 2 | 15 / 89 | 50–120 GB Docker images | Docker Desktop (WSL2) + reachable endpoint | Stage 1: ~2–5 h; Stage 2: ~15–30 h |

Quick Profile uses a frozen, seed-pinned stratified manifest committed at `benchmarks/manifests/aa_quick_v1.json` so every contributor runs the exact same 60 task IDs without cherry-picking.

## Quickstart Commands

### 1. Fetch datasets (zero-auth default)

```bash
uv run python benchmarks/fetch_datasets.py --track aa
```

### 2. Optional: Enable gated GPQA Diamond

GPQA Diamond is excluded from the zero-auth default download. Accept the dataset license on Hugging Face, export your token, and rerun fetch:

```bash
# Linux / macOS
export HF_TOKEN=hf_xxxxxxxxxxxxxxxxxxxxxxxxx
uv run python benchmarks/fetch_datasets.py --track aa

# PowerShell
$env:HF_TOKEN = "hf_xxxxxxxxxxxxxxxxxxxxxxxxx"
uv run python benchmarks/fetch_datasets.py --track aa
```

### 3. Dry-run verification (zero live LLM calls)

Checks dataset integrity, manifest loading, out-of-sandbox grader isolation, and telemetry parsers before spending GPU time:

```bash
uv run python benchmarks/run_bench.py --track aa --profile quick --dry-run
```

### 4. Run the AA Public Track baseline ladder

Replace `--base-url` and `--model` with your local or remote OpenAI-compatible **Model Node**:

```bash
uv run python benchmarks/run_bench.py \
  --track aa \
  --profile quick \
  --harnesses raw,minimal,penna \
  --base-url http://127.0.0.1:8080/v1 \
  --model your-model-name \
  --timeout 300
```

Run the full public track by switching `--profile quick` to `--profile full`.

### 5. Companion tracks

```bash
# Agentic Workspace Track (Tier 1: Penna vs mcode)
uv run python benchmarks/run_bench.py --tier 1 --dry-run
uv run python benchmarks/run_bench.py --tier 1 --harnesses penna,mcode \
  --base-url http://127.0.0.1:8080/v1 --model your-model-name --timeout 300
```

For Harbor Terminal-Bench 2.0 setup and Docker commands, see [harbor/README.md](harbor/README.md).

## Reading the Scorecard

Each run writes raw per-task JSON outputs, stream logs, and a summary scorecard under `benchmarks/results/<timestamp>/`.

| Metric | Meaning | How to Interpret |
| --- | --- | --- |
| `Pass@1` | Share of tasks passing strict deterministic grading on a single attempt | Any timeout, crash, harness error, or grader exception counts as `FAIL`. |
| **Harness Lift** (`Δpp`) | Percentage-point change between runners (`penna - minimal`, `penna - raw`, `minimal - raw`) | Positive `penna - minimal` shows net gain from Penna's harness over bare tool access; negative values flag overhead or loop/prompt bugs. |
| `penna_only_pass` | Tasks passed by `penna` and failed by the baseline | Paired wins. |
| `baseline_only_pass` | Tasks passed by the baseline and failed by `penna` | **Paired regressions.** Always inspect these even when aggregate `Pass@1` rises. |
| McNemar `p`-value | Exact two-sided McNemar test on discordant pairs (`penna_only_pass` vs `baseline_only_pass`) | Values `< 0.05` indicate a statistically significant win/loss skew; on the 60-task Quick Profile, small deltas typically require `--profile full` for statistical power. |
| `Tokens per Solved Task` | Total prompt + completion tokens consumed divided by solved task count | Catches brute-force retry loops that gain pass rate at unsustainable token cost. Lower is better for equal `Pass@1`. |
| SciCode Subproblem vs Main Pass Rate | Fraction of individual scientific subproblems passed vs full main problems (all subproblems solved in sequence) | Subproblem pass rate shows local scientific coding accuracy; main pass rate reflects multi-step compounding reliability and error propagation. |
| Operational telemetry | `KV cache hit %`, turns, tool calls, tool error rate, loop/timeout aborts, wall-clock seconds | Diagnoses *why* a score moved (for example, prompt-prefix churn lowering KV cache hit rate or runaway repetition hitting aborts). |

## Fairness Rules

All AA Public Track comparisons enforce four invariants:

1. **Hidden tests stay out-of-sandbox.** Grader scripts, reference answers, and hidden unit tests are never copied into runner working directories.
2. **Web tools are disabled.** `WebFetch`, `WebSearch`, and `Browser` are turned off across all runners to avoid leaking published answers.
3. **Identical model and runtime envelope.** Every runner shares the same `--base-url`, `--model`, decoding parameters, and `--timeout`.
4. **Zero-trust scoring.** No LLM judges, no skipped failures, no silent retries outside the runner under test.

## Transparent Methodology & Artificial Analysis Disclaimer

The **AA Public Track** is an independent, reproducible subset inspired by the publicly available, deterministically gradable components of [Artificial Analysis](https://artificialanalysis.ai) evaluations. It is **not** Artificial Analysis's composite Intelligence Index and must not be labeled as an equivalent score:

- **Proprietary suites excluded:** `AA-Briefcase`, `AA-LCR`, `AA-Omniscience`, and `FrontierCode-AA` are closed and cannot be downloaded or executed locally.
- **LLM-judged suites excluded:** `HLE` (open-ended) and `τ²-Bench` require external judge models and are excluded to preserve zero-LLM-judge deterministic reproducibility.
- **Quick Profile is a stratified subset:** `benchmarks/manifests/aa_quick_v1.json` selects 60 tasks with a fixed public seed for fast single-GPU iteration. It has higher variance than `--profile full`.

Whenever publishing or comparing results from this directory, always cite:

1. Track (`aa`, Agentic Workspace `--tier 1`/`--tier 2`, or Harbor Terminal-Bench stage)
2. Profile and manifest version/seed (`quick` / `aa_quick_v1.json` or `full`)
3. Exact model identifier, quantization, and server backend
4. Decoding parameters and per-task timeout
5. Runner versions (`penna` git SHA, `minimal`, `mcode`, or `Terminus-2`)
