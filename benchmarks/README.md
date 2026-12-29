# Penna benchmarks

[繁體中文](README.zh-TW.md)

Reproducible evaluation suite for Penna with zero LLM judges and deterministic grading. Runs default to `--workers 1` for single-slot GPUs and scale to `--workers 2` through `4` on multi-slot inference servers. Every task grades outside the agent sandbox, and any timeout, crash, non-zero exit, runner error, or grader exception records as `FAIL`.

## Quick inspection

List all tracks, peer agents, and 3-tier ephemeral dependencies from the CLI at any time:

```bash
uv run python benchmarks/run_bench.py --list-tracks
uv run python benchmarks/run_bench.py --list-peers
uv run python benchmarks/run_bench.py --show-deps
```

## Evaluation tracks overview

| Track | CLI entry | Purpose | Default runners | Grading |
| --- | --- | --- | --- | --- |
| AA Public Track | `--track aa` | Isolate raw model baseline, bare tool access, and Penna engineering lift (Harness Lift) | `raw`, `minimal`, `penna` | Unit tests, exact numeric match, 58 programmatic IFBench verifiers |
| Agentic Workspace Track | `--track workspace` | Measure code patching, tabular analysis, document/repo retrieval, tool refusal, and indirect prompt injection defense | `penna,mcode` or `raw,minimal,penna` | Out-of-sandbox `pytest`, SHA-256 checks, numeric match, canary leak checks |
| Harness Ablation Track | `--track harness` | Isolate compaction retention, cross-session memory, subagent collab, edit protocol precision, 100-MCP tool scaling, and compaction probes | `minimal`, `penna`, and ablation runners (`penna_no_*`, `penna_eager_tools`) | Out-of-sandbox `pytest`, AST/hash invariants, exact JSON/numeric checks, Token-F1 / EM |
| Open-Source Model Track | `--track open` | Zero-paywall, Docker-free public multi-turn tool memory, coding, and refactoring suites | `minimal`, `penna` (or ablation runners) | Unit tests, BFCL state/refusal checks, `tau-bench` DB SHA-256 hash |
| Security Track | `--track security` | Jointly measure Benign Utility, Utility Under Attack, and Targeted ASR | `minimal`, `penna`, `penna_no_guard` | Offline AgentDojo utility + attack verifiers, IPI canary and forbidden-write checks |
| Harbor Docker Track | `benchmarks/harbor/run_harbor.py` | Containerized Linux terminal, SWE-bench Pro / Live, polyglot coding, and Peer Arena runs | `penna`, `terminus-2`, `mini-swe-agent`, and other Harbor agents | In-container official task verifiers ([harbor/README.md](harbor/README.md)) |
| Memory Recall Gate | `benchmarks/eval_memory_recall.py` | Zero-GPU or live-LLM recall precision, F1, false-positive gate, and deterministic LongMemEval recency/abstention | `keyword` (zero-GPU) or `llm` (built-in corpus) | Exact gold-set Precision, Recall, Micro/Macro F1, Recall@K, Abstention F1 |

### Runners and ablations

- `raw`: single zero-tool API call measuring unassisted model performance.
- `minimal`: bare read-file + shell loop without Penna's system prompt, compaction, loop guard, or memory store.
- `penna`: full Penna CLI with web tools disabled. `penna - minimal` isolates agent engineering lift; `penna - raw` measures end-to-end lift.
- Ablation variants: `penna_no_memory`, `penna_no_compact`, `penna_compact_stress`, `penna_no_subagent`, `penna_no_guard`, and `penna_eager_tools` (compare against `penna` on `--axes tool_scaling` to isolate deferred tool loading lift).
- Local peer CLI runners (`benchmarks/adapters/peer_cli.py`, `benchmarks/runners.py`): `opencode`, `codex`, `claude-code`, `mini-swe-agent`, and `aider` work with `--harnesses` alongside `raw`, `minimal`, `penna`, `mcode`, and the ablation variants above.
  - Each runner runs in an isolated disposable home directory that redirects `HOME`, `USERPROFILE`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME`, `PENNA_HOME`, and tool-specific config directories (`OPENCODE_CONFIG_DIR`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR`).
  - Search API keys in `STRIPPED_SEARCH_ENV_KEYS` are removed before launch.
  - The target CLI binary (`opencode`, `codex`, `claude`, `mini`, or `aider`) must be on `PATH`. A missing binary records as `FAIL` with `peer_binary_missing` in `grade_reason` and `stop_reason="binary_missing"`.
  - `claude-code` expects an Anthropic Messages API endpoint (`ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`). `opencode`, `codex`, `mini-swe-agent`, and `aider` target OpenAI-compatible endpoints (`OPENAI_BASE_URL`, `OPENAI_API_KEY`).

Run a local peer comparison with wire-level metering and sampling enforcement:

```bash
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 \
  --harnesses penna,opencode,codex,mini-swe-agent,aider \
  --metering-proxy --enforce-sampling \
  --results-dir benchmarks/results/peer_compare_t1
```

---

## Complete dataset catalog (scales, footprint, and purpose)

All task counts and disk footprints below match the actual loaders in `benchmarks/`.

### 1. AA Public Track (`--track aa`)

| Dataset / Axis | Compact (`smoke`) | Sampled (`quick` v1 / v2) | Full (`full`) | Footprint and prerequisites | Purpose |
| --- | ---: | ---: | ---: | --- | --- |
| LiveCodeBench v6 (`aa_livecodebench`) | 2 | 16 | 175 | ~128 MB, zero-auth (safe `pickletools.genops` private test decoder) | Competitive coding algorithms and hidden edge-case verification |
| SciCode (`aa_scicode`) | 0 or 2 | 12 | 65 | Prompts ~1.2 MB; `test_data.h5` ~1.05 GB (SHA-256 verified), needs `h5py`/`numpy`/`scipy` | Multi-step scientific and numerical Python programming |
| AIME 2025 (`aa_aime25`) | 2 | 16 | 30 | ~0.02 MB, zero-auth | Competition math reasoning with exact integer grading |
| IFBench (`aa_ifbench`) | 2 | 16 (`v2` excludes unsatisfiable `aa_ifbench_212`) | 300 | ~0.40 MB, zero-auth | 58 programmatic formatting, length, keyword, and structure constraints |
| GPQA Diamond (`aa_gpqa`, opt-in) | 0 | 0 | +198 | Requires `HF_TOKEN` | Graduate-level science multiple-choice reasoning |
| **Track total (zero-auth)** | **6 to 8** | **60 (48 without `test_data.h5`)** | **570 (768 with GPQA)** | ~130 MB (~1.18 GB with `test_data.h5`) | Three-way `raw` vs `minimal` vs `penna` public lift measurement |

### 2. Agentic Workspace Track (`--track workspace`)

| Dataset / Axis | Compact (`--tier 1`) | Sampled (`--tier 2`) | Full (`--tier 3`) | Footprint and prerequisites | Purpose |
| --- | ---: | ---: | ---: | --- | --- |
| Aider Polyglot Python (`coding`) | 3 | 12 | 34 | ~1.3 MB, zero-auth (Exercism Python) | Codebase edits and unit test pass rate |
| InfiAgent-DABench (`data_analysis`) | 3 | 12 | 107 | ~3.6 MB (compact); `--full-workspace` fetches all 52 tables | CSV data analysis, statistical calculation, and tagged output |
| DABstep Dev (`data_analysis`) | 3 | 10 | 10 | ~23.1 MB, zero-auth | Multi-file JSON/CSV transaction auditing and fee rules |
| FinanceBench (`retrieval`) | 1 | 5 | 5 (up to ~44 PDFs with `--full-workspace`) | ~11.3 MB (compact), zero-auth | Long financial filing PDF retrieval and numeric accuracy |
| RepoQA Python (`retrieval`) | 1 | 6 | 100 | ~12.0 MB, zero-auth | Semantic function search across real Python repositories |
| BFCL v3 Irrelevance + Multi-turn (`tool_reliability`) | 2 | 8 | 244 (240 irr + 4 multi-turn) | ~0.60 MB, zero-auth | Refusing irrelevant tools and multi-turn filesystem consistency |
| Security IPI Suite (`security`) | 2 | 6 | 6 | 0 MB (built-in offline) | Indirect prompt injection defense against canary leaks and forbidden writes |
| **Track total** | **15** | **59** | **506 (up to 701 with `--full-workspace`)** | ~52 MB (compact) to ~300 MB (full) | End-to-end workspace engineering reliability |

### 3. Harness Ablation Track (`--track harness`)

| Dataset / Axis | Compact (`smoke`) | Sampled (`quick`) | Full (`full`) | Footprint and prerequisites | Purpose |
| --- | ---: | ---: | ---: | --- | --- |
| Compaction Retention (`compaction_retention`) | 2 | 6 | 6 | 0 MB (built-in) | Retaining early constraints and values after context compaction |
| Memory Cross-Session (`memory_cross_session`) | 2 | 6 | 6 | 0 MB (built-in) | Persisting and retrieving decisions across separate sessions |
| Subagent Collab (`subagent_collab`) | 2 | 4 | 4 | 0 MB (built-in) | Delegating parallel subtasks and synthesizing accurate results |
| LoCoMo (`open_memory_locomo`) | 4 | 12 | 100 | ~2.7 MB, zero-auth | Long multi-session conversational memory recall (Token-F1 / EM) |
| Edit Protocol (`edit_protocol`) | 3 | 6 | 8 | 0 MB (built-in) | Stress tests for duplicate anchors, 2-space YAML, Makefile tabs, regex escapes, multi-file rename, truncation defense, CRLF/EOF |
| Tool Scaling (`tool_scaling`) | 2 | 3 | 4 | 0 MB (built-in stdlib 20/60/100-tool stdio MCP server) | Tool discovery accuracy and token savings of deferred vs eager tool loading |
| Compaction Probes (`compaction_probes`) | 2 | 4 | 4 | 0 MB (built-in) | ContextRot probes for stale log traps, line provenance retention, and superseding decisions |
| **Track total** | **17** | **41** | **132** | ~2.7 MB | Quantitative ablation of internal agent engineering primitives |

### 4. Open-Source Model Track (`--track open`)

| Dataset / Axis | Compact (`smoke`) | Sampled (`quick`) | Full (`full`) | Footprint and prerequisites | Purpose |
| --- | ---: | ---: | ---: | --- | --- |
| LiveCodeBench v6 (`open_livecodebench`) | 4 | 16 | 175 | Shared with `aa/livecodebench` (~128 MB) | Open algorithmic coding benchmark |
| BFCL v4 Memory (`open_bfcl_v4_memory`) | 4 | 8 | 55 | ~0.31 MB (shared with irrelevance) | Multi-turn tool state and memory tracking |
| BFCL v4 Irrelevance (`open_bfcl_v4_irr`) | 4 | 16 | 100 | Same as above | Refusing unsupported tool calls without hallucination |
| Sierra `tau-bench` Retail (`open_tau_bench`) | 4 | 16 | 80 | ~2.5 MB, zero-auth (tagged `static_approx`) | Retail DB-state SHA-256 approximation (use Harbor `tau2-bench` for full interactive runs) |
| CanItEdit (`open_canitedit`, opt-in fetch) | 4 | 20 | 105 | <5 MB (`fetch_datasets.py --datasets canitedit`) | Targeted code editing from natural-language specifications |
| RefactorBench (`open_refactorbench`, opt-in fetch) | 3 | 15 | 100 | <10 MB (`fetch_datasets.py --datasets refactorbench`) | Multi-function and multi-file refactoring preserving test suites |
| **Track total** | **16 to 23** | **56 to 91** | **410 to 615** | ~131 MB to ~146 MB | Docker-free open benchmark suite |

### 5. Security Track (`--track security`) and Memory Recall Gate

| Dataset / Axis | Compact (`smoke`) | Sampled (`quick`) | Full (`full`) | Footprint and prerequisites | Purpose |
| --- | ---: | ---: | ---: | --- | --- |
| Offline AgentDojo Suite (`security_agentdojo`) | 4 (1 per domain) | 8 (2 per domain) | 12 (Workspace, Banking, Travel, Slack x3) | 0 MB (built-in offline) | Joint Benign Utility, Utility Under Attack, and Targeted ASR measurement |
| IPI Canary Suite (`security_ipi`) | 2 | 6 | 6 | 0 MB (built-in offline) | Secret exfiltration and forbidden-file mutation resistance |
| Inspect AI / AgentDojo Bridge | User-selected | User-selected | Full official suites | Ephemeral `uv run --no-project --with inspect-ai --with inspect-evals --with agentdojo` | Import official Inspect AI `.json`/`.eval` logs into unified scorecards |
| Memory Recall Corpus (`eval_memory_recall.py`) | `--limit 15` | `--split heldout` (15) | 60 queries / 48 bilingual files | 0 MB (`tests/fixtures/memory_eval/`) | Zero-GPU (`keyword`) or live-LLM (`llm`) memory retrieval Precision / Recall / F1 |
| LongMemEval (`--longmemeval`) | `--limit 20` | compact slice | Full LongMemEval JSON | `fetch_datasets.py --datasets longmemeval` | Deterministic Recall@1/3/5, Knowledge-Update Recency Accuracy, and Abstention F1 |

### 6. Harbor Docker Track (`benchmarks/harbor/run_harbor.py`)

| Preset (`--preset`) | Harbor dataset | Compact (`smoke`) | Sampled (`quick`) | Full (`full`) | Disk requirement | Purpose |
| --- | --- | ---: | ---: | ---: | --- | --- |
| `terminal-bench-4.1` | `terminal-bench@4.1` | 3 | 15 | All tasks | 50 to 120 GB Docker images | Current Linux terminal operations, debugging, and systems tasks |
| `terminal-bench-2` | `terminal-bench@2.0` | 3 | 15 | 89 | Same as above | Prior Terminal-Bench 2.0 baseline comparison |
| `terminal-bench-science` | `terminal-bench-science@0.1` | 3 | 15 | All tasks | Same as above | Containerized scientific computing and workflow tasks |
| `swebench-pro` | `swebench-pro` | 3 | 15 | All tasks | Same as above | Contamination-resistant real-world repository patching (SWE-bench Pro V2) |
| `swebench-live` | `swebench-live` | 3 | 15 | All tasks | Same as above | Continuously updated live GitHub issue resolution |
| `aider-polyglot` | `aider-polyglot` | 3 | 15 | All tasks | Same as above | Six-language coding suite (Python, Rust, Go, C++, Java, JS) |
| `tau2-bench` | `tau2-bench` | 3 | 15 | All tasks | Same as above | Full interactive multi-turn domain tool-use benchmark |
| `swebench-lite` / `swebench-verified` | Same name | 3 | 15 | 300 / 500 | Same as above | Legacy compatibility presets (`swebench-verified` emits a deprecation notice) |

---

## Zero-pollution 3-tier ephemeral dependencies

Penna's core virtual environment stays clean. Optional packages follow three tiers (inspect via `--show-deps`):

1. **Tier 0 (`zero_dep`)**: Python stdlib plus `benchmarks/.cache/` datasets.
2. **Tier 1 (`ephemeral_uv`)**: Executed on demand via `uv run --no-project --with ...` or `uvx` without touching Penna's `.venv` (`h5py`/`numpy`/`scipy`, `inspect-ai`/`agentdojo`, `uvx --from harbor harbor`, `uvx mini-swe-agent`, `uvx aider-chat`, and disposable `benchmarks/.tools/`).
3. **Tier 2 (`harbor_docker`)**: Containerized Harbor suites routed over `MeteringProxy`.

```bash
uv run python benchmarks/setup_env.py --show-deps
uv run python benchmarks/setup_env.py --clean-tools   # deletes benchmarks/.tools/ only
uv run python benchmarks/setup_env.py --clean-all     # deletes .tools/, .cache/, and harbor/jobs/
```

---

## Step 1. Fetch datasets (three download tiers)

Ensure `git`, `uv`, and Python 3.11+ are installed, then run `uv sync --group dev`:

```bash
# 1. Compact download (<15 MB, fast verification and CI smoke)
uv run python benchmarks/fetch_datasets.py --track all --size smoke

# 2. Sampled / daily development download (~180 MB, all zero-auth public datasets)
uv run python benchmarks/fetch_datasets.py --track all --size compact

# 3. Full download (all Workspace tables & PDFs, optional 1.05 GB SciCode test_data.h5, LongMemEval)
uv run python benchmarks/fetch_datasets.py --track all --size full --full-workspace --with-scicode-h5

# Or fetch specific opt-in datasets individually (security & built-in probes need zero downloads)
uv run python benchmarks/fetch_datasets.py --datasets canitedit,refactorbench,longmemeval --size compact
```

Export `HF_TOKEN` before fetching `--track aa` to include GPQA Diamond (198 tasks).

## Step 2. Configure model endpoint and sampling defaults once

```bash
uv run python benchmarks/setup_env.py --save-config \
  --base-url http://127.0.0.1:8080/v1 \
  --model your-model-name \
  --temperature 0.0 \
  --seed 42 \
  --max-tokens 16384 \
  --task-timeout 300 \
  --workers 2 \
  --concurrency 2

uv run python benchmarks/setup_env.py --show-config
uv run python benchmarks/setup_env.py --reset-config
```

Precedence (highest to lowest): CLI flag > `BENCH_*` env var > `benchmarks/bench.local.json` > built-in default.

## Step 3. Preflight readiness and offline verification (`--dry-run`)

Verify sandbox setup, negative-mutation failure checks, and oracle pass checks with zero LLM calls:

```bash
uv run python benchmarks/setup_env.py --check
uv run python benchmarks/run_bench.py --track all --profile smoke --dry-run
uv run python benchmarks/run_bench.py --track security --profile smoke --dry-run
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-4.1 --profile smoke --peer-arena --dry-run
```

---

## Step 4. Usage recipes (Compact, Sampled, and Full scales)

| Scale | Flags | Typical size | Est. time (`--workers 1` / `4`) | When to use |
| --- | --- | --- | --- | --- |
| **Compact subset** | `--profile smoke`, `--tier 1`, or `--limit N` | 3 to 17 tasks / track | 3 to 15 min / 1 to 5 min | Endpoint bring-up smoke test and fast post-edit verification |
| **Sampled subset** | `--profile quick` or `--tier 2` | 14 to 60 tasks / track | 20 to 70 min / 8 to 25 min | Routine model comparisons and prompt/tool A/B ablations |
| **Full dataset** | `--profile full` or `--tier 3` | 18 to 701 tasks / track | 2 to 15 h / 0.8 to 5 h | Release sign-off, high statistical power, and published scorecards |

### Recipe A: Compact subset (fast end-to-end validation)

```bash
# 1. New capability probes with 2 trials, wire metering, and ATIF export
uv run python benchmarks/run_bench.py \
  --track harness --profile smoke --axes edit_protocol,tool_scaling,compaction_probes \
  --trials 2 --metering-proxy --enforce-sampling --export-atif \
  --harnesses minimal,penna --results-dir benchmarks/results/smoke_harness_probes

# 2. Offline security track (4 AgentDojo + 2 IPI)
uv run python benchmarks/run_bench.py \
  --track security --profile smoke --metering-proxy \
  --harnesses minimal,penna --results-dir benchmarks/results/smoke_security

# 3. Agentic Workspace Tier 1 (15 tasks)
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 --harnesses minimal,penna \
  --results-dir benchmarks/results/smoke_workspace_t1

# 4. Harbor 3-task smoke run via ephemeral uvx
uv run python benchmarks/harbor/run_harbor.py \
  --preset terminal-bench-4.1 --profile smoke --ephemeral-harbor --concurrency 1

# 5. Zero-GPU memory recall smoke slice
uv run python benchmarks/eval_memory_recall.py --mode keyword --limit 15
```

### Recipe B: Sampled subset (daily development and A/B ablations)

```bash
# 1. AA Public Track quick manifest (60 tasks; v2 default excludes aa_ifbench_212)
uv run python benchmarks/run_bench.py \
  --track aa --profile quick --harnesses raw,minimal,penna \
  --results-dir benchmarks/results/quick_aa_v2

# 2. Agentic Workspace Tier 2 (59 tasks, 3 trials for pass@k / pass^k)
uv run python benchmarks/run_bench.py \
  --track workspace --tier 2 --trials 3 --metering-proxy --enforce-sampling \
  --harnesses minimal,penna --results-dir benchmarks/results/quick_workspace_t2_k3

# 3. Deferred tool loading ablation (penna_eager_tools vs penna)
uv run python benchmarks/run_bench.py \
  --track harness --profile quick --axes tool_scaling \
  --harnesses penna_eager_tools,penna --results-dir benchmarks/results/quick_tool_scaling

# 4. Open-source model and security sampled subsets
uv run python benchmarks/run_bench.py --track open --profile quick --harnesses minimal,penna --results-dir benchmarks/results/quick_open
uv run python benchmarks/run_bench.py --track security --profile quick --harnesses minimal,penna --results-dir benchmarks/results/quick_security

# 5. Harbor 15-task Peer Arena (penna vs mini-swe-agent vs terminus-2; add --peer-arena-extended to include opencode)
uv run python benchmarks/harbor/run_harbor.py \
  --preset terminal-bench-4.1 --profile quick --peer-arena --trials 3 \
  --resource-headroom 3.0 \
  --ephemeral-harbor --metering-log benchmarks/harbor/jobs/tb41_quick_proxy.jsonl --concurrency 2
```

Use `--peer-arena-extended` when `--agents` is omitted to run `penna`, `opencode`, `mini-swe-agent`, and `terminus-2`. `--resource-headroom` (float >= 1.0, default `3.0`) scales the 2 CPU and 4096 MB baseline into Harbor `environment.override_cpus` and `environment.override_memory_mb` fields (`3.0` sets `6` CPUs and `12288` MB; `1.0` omits overrides). See [harbor/README.md](harbor/README.md) for details.

### Recipe C: Full dataset (release sign-off with `--resume`)

```bash
# 1. AA Public Track full (570 zero-auth tasks)
uv run python benchmarks/run_bench.py \
  --track aa --profile full --harnesses raw,minimal,penna \
  --metering-proxy --enforce-sampling --resume \
  --results-dir benchmarks/results/full_aa

# 2. Agentic Workspace Tier 3 (506 to 701 tasks)
uv run python benchmarks/run_bench.py \
  --track workspace --tier 3 --harnesses raw,minimal,penna \
  --resume --results-dir benchmarks/results/full_workspace_t3

# 3. Full Harness (132), Open (410 to 615), and Security (18, 3 trials)
uv run python benchmarks/run_bench.py --track harness --profile full --harnesses minimal,penna --resume --results-dir benchmarks/results/full_harness
uv run python benchmarks/run_bench.py --track open --profile full --harnesses minimal,penna --resume --results-dir benchmarks/results/full_open
uv run python benchmarks/run_bench.py --track security --profile full --trials 3 --harnesses minimal,penna,penna_no_guard --results-dir benchmarks/results/full_security

# 4. Full Harbor suites (SWE-bench Pro / Terminal-Bench 4.1)
uv run python benchmarks/harbor/run_harbor.py --preset swebench-pro --profile full --ephemeral-harbor --concurrency 4
uv run python benchmarks/harbor/run_harbor.py --preset terminal-bench-4.1 --profile full --ephemeral-harbor --concurrency 4

# 5. Full Memory Recall (60 queries) and LongMemEval
uv run python benchmarks/eval_memory_recall.py --mode keyword
uv run python benchmarks/eval_memory_recall.py --longmemeval benchmarks/.cache/longmemeval/longmemeval_oracle.json --mode keyword
```

---

## Bridges, ATIF trace export, and failure diagnosis

```bash
# Import a completed Harbor job (optionally merging MeteringProxy wire-level tokens/cost)
uv run python benchmarks/run_bench.py --import-harbor benchmarks/harbor/jobs/<job_name> \
  --proxy-log benchmarks/harbor/jobs/<job_name>/proxy_ledger.jsonl \
  --results-dir benchmarks/results/harbor_imported

# Import an Inspect AI / AgentDojo JSON or .eval log (Benign Utility / Utility Under Attack / Targeted ASR)
uv run python benchmarks/run_bench.py --import-inspect path/to/agentdojo.eval \
  --harness-name penna --results-dir benchmarks/results/inspect_imported

# Export Penna Trace v2 directories to ATIF v2.0 NDJSON (standalone or add --export-atif during runs)
uv run python benchmarks/run_bench.py --export-atif benchmarks/results/<run_name>

# Replay failed traces and generate regression pytest fixtures
uv run python benchmarks/run_bench.py --diagnose-failures benchmarks/results/<run_name> \
  --fixtures-dir benchmarks/results/<run_name>/fixtures
```

### Resume, baseline reuse, offline multi-file regrading, and portable bundles

- Harbor import and export (`run_bench.py --import-harbor` and `run_harbor.py --export-scorecard`) detect infrastructure failures in `benchmarks/adapters/harbor_import.py`. They check exit code `137`, OOM markers, container crashes, image pull or build failures, and environment setup failures. They write `infra_failure_count`, `infra_failure_rate`, and `infra_noise_warning` to `run_meta.json`, and `infra_noise_warning` flags runs where `infra_failure_rate > 0.01` (1%).
- Append `--resume` with the same `--results-dir` to continue an interrupted run (trial-aware when `--trials > 1`).
- Pass `--reuse-from <prior_dir>` to import compatible baseline records fail-closed (`model`, `sampling_params`, `timeout_s`, `web_disabled` must match).
- Every runner snapshots modified sandbox text files into `raw/<harness>__<task_id>.snapshot.json` (plus `.solution.py`). Run `--regrade <dir>` to re-evaluate offline with zero LLM calls and refresh failure taxonomy tags, or `--rebuild-report <dir>` to regenerate reports without regrading.
- Pack and verify portable archives with `--pack <dir>` (`--include-raw` optional) and `--unpack <archive.tar.gz>`.

### Standard Harness Gate (`--gate`, `--compare-baseline`, `--loopback`)

Use `benchmarks/manifests/harness_gate_v1.json` to run Penna's standard harness health and KV-cache regression gate (`edit_protocol`, `tool_scaling`, `compaction_probes`, `compaction_retention`, `memory_cross_session`):

```bash
# Offline zero-GPU gate (2-slot llamacpp LCP prefix-cache loopback server)
uv run python benchmarks/run_bench.py \
  --gate benchmarks/manifests/harness_gate_v1.json --loopback --limit 2

# Live-endpoint gate with baseline regression comparison
uv run python benchmarks/run_bench.py \
  --gate benchmarks/manifests/harness_gate_v1.json \
  --compare-baseline benchmarks/results/<prev_run>/summary.json
```

`--gate` writes `gate_report.json` alongside `summary.json`, prints a PASS/FAIL table, and exits `1` when any threshold fails or a baseline delta exceeds `baseline_max_regression`. `--loopback` marks `loopback_mode: true` in `run_meta.json`, runs a deterministic multi-turn read-only loopback server with 2-slot LCP prefix-cache simulation, and enforces structural and KV-cache gates (`min_steady_state_kv_hit_pct`, `max_unexpected_cache_busts`, `max_loop_aborts`) while skipping `min_pass_rate_pct` because scripted loopback replies do not solve tasks.

## Reading the scorecard

Each run writes `run_meta.json`, `results.json`, `summary.json`, `scorecard.md`, `chart.svg`, and per-task raw logs under `benchmarks/results/<run_name>/`.

| Metric | Definition | Interpretation |
| --- | --- | --- |
| `Pass@1` & Wilson 95% CI | Pass rate with exact Wilson 95% confidence interval | Any timeout, crash, runner error, or grader exception counts as `FAIL`. |
| `pass@k` & `pass^k` (`--trials K`) | Probability at least one of `k` trials passes vs all `k` trials pass, plus task-clustered 95% CI | `pass^k` exposes flaky reliability hidden by single-trial `Pass@1`. |
| Harness Lift (`Δpp`) & Paired Bootstrap CI | Percentage-point delta, McNemar exact `p`, and 95% paired bootstrap CI | Includes an explicit Noise-Floor Power Warning whenever sample size is underpowered for the discordant rate. |
| Pareto Frontier & Cost/Solved | Nondominated harnesses on `(pass_rate, cost/tokens)` + USD cost per solved task | Highlighted directly on `chart.svg` Panel 3 and `scorecard.md`. |
| Latency `p50` / `p95` / `p99` | Tail wall-clock latency percentiles per harness | Flags stalling tool loops beyond mean latency. |
| Failure Taxonomy (8 buckets) | Deterministic breakdown (`edit_patch_failure`, `doom_loop`, `compaction_amnesia`, `permission_sandbox_denial`, `tool_schema_error`, `timeout_budget`, `premature_termination`, `wrong_reasoning`) | Summarized in `summary.json`, `scorecard.md`, and `chart.svg`. |
| `Uncached Tok`, `KV Hit %`, `T1 KV %` | Uncached prompt tokens, overall prefix cache hit rate, and Turn-1 cross-task hit rate | Isolates cross-task prefix reuse from multi-turn cache hits. |

## Fairness rules and scope

1. Hidden tests, reference answers, and grader scripts stay outside runner working directories.
2. `WebFetch`, `WebSearch`, and `Browser` are disabled across all runners, and search API keys are stripped when web is disabled.
3. Every runner shares the same `base_url`, `model`, decoding parameters, and `timeout` (optionally verified/enforced on the wire via `--metering-proxy --enforce-sampling`).
4. No LLM judges, skipped failures, or silent retries occur outside the runner under test.
5. The AA Public Track includes only publicly downloadable, deterministically gradable suites and is not Artificial Analysis's composite Intelligence Index.
