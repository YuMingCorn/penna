# Architecture Health Audit: `src/penna` (Phase 0–3, Read-Only)

- **Date**: 2026-12-19
- **Scope**: `src/penna` (read-only diagnosis through Phase 3; no production code or CI files modified)
- **Baseline JSON**: [`2026-12-19-arch-baseline.json`](./2026-12-19-arch-baseline.json)

---

## Phase 0: Baseline Metrics (S4 Git History)

Measured via `git_hotspots.py` (last 500 commits, excluding bulk commits > 30 files):

- **Commits scanned**: 500
- **Commits analyzed**: 476 (excluded 24 bulk commits > 30 files)
- **Change dispersion**: avg **5.6 files/commit**, avg **2.3 modules/commit** (**77.7%** multi-module commits)

---

## Phase 1: S1–S5 Diagnostic Findings

### S1: Inventory & Reachability

- **Total size**: **122 Python files**, **63,313 LOC**

| Subpackage | Files | LOC | Share |
|---|---:|---:|---:|
| `cli` | 33 | 22,406 | 35.4% |
| `context` | 16 | 13,402 | 21.2% |
| `runtime` | 16 | 10,556 | 16.7% |
| `tools` | 16 | 6,152 | 9.7% |
| `model` | 14 | 5,555 | 8.8% |
| `permission` | 7 | 3,090 | 4.9% |
| `task` | 4 | 956 | 1.5% |
| `utils` | 11 | 671 | 1.1% |
| `config` | 3 | 508 | 0.8% |
| `(root)` + `__main__` | 2 | 17 | <0.1% |

- **Dead code / orphan files**: **0** substantive dead modules (5 unreachable files are 0–27 LOC package `__init__.py` markers: `config`, `model`, `permission`, `task`, `utils`).
- **Junk-drawer check**: `utils/` is small and focused (671 LOC, `Ca=7, Ce=1, I=0.12`); not a junk drawer.

---

### S2: Dependency Structure

| Subpackage | `Ca` | `Ce` | Instability (`I`) | Outgoing Dependencies |
|---|---:|---:|---:|---|
| `config` | 7 | 0 | **0.00** | `[]` |
| `utils` | 7 | 1 | **0.12** | `config` |
| `task` | 3 | 3 | **0.50** | `config, runtime, utils` |
| `tools` | 5 | 5 | **0.50** | `config, context, runtime, task, utils` |
| `model` | 4 | 5 | **0.56** | `config, context, runtime, tools, utils` |
| `permission` | 3 | 4 | **0.57** | `context, model, tools, utils` |
| `context` | 5 | 7 | **0.58** | **`cli`**, `config, model, permission, runtime, tools, utils` |
| `runtime` | 5 | 7 | **0.58** | `config, context, model, permission, task, tools, utils` |
| `cli` | 2 | 8 | **0.80** | `config, context, model, permission, runtime, task, tools, utils` |
| `__main__` | 0 | 1 | **1.00** | `cli` |

#### Cycles
- **Top-level module SCCs**: **0**
- **Subpackage SCCs (top-level & all runtime imports)**: **1 giant 7-subpackage cycle**:
  `['cli', 'context', 'model', 'permission', 'runtime', 'task', 'tools']`
- **Lazy/runtime module SCCs (6)**:
  1. `penna.cli.spinner <-> penna.cli.theme <-> penna.context.config <-> penna.context.compact <-> penna.tools.base`
  2. `penna.context.plugins <-> penna.context.settings`
  3. `penna.context.project <-> penna.permission.trust`
  4. `penna.cli.model_panel <-> penna.cli.panel`
  5. `penna.cli.app <-> penna.cli.commands <-> penna.cli.completion <-> penna.cli.input_layer <-> penna.cli.steering`
  6. `penna.cli <-> penna.cli.launch <-> penna.cli.screen`

#### Root-Cause Reverse-Stability Edges
1. **`context (I=0.58) -> cli (I=0.80)`** (1 top-level edge):
   - `src/penna/context/config.py:20` imports `SPINNER_PRESET_CHOICES`, `THINKING_VISUAL_CHOICES`, `validate_custom_frames` from `penna.cli.spinner`. This single edge pulls `cli` into the 7-subpackage cycle.
2. **`model / tools / task -> runtime`** (21 edges):
   - Low-level primitives `penna.runtime.events` and `penna.runtime.limits` (`bounded_gather`, `settle`) live inside `runtime/`, forcing `model` (`client.py:20,30`, `pool.py:14,25`, `classifier.py:13,14`, `providers/*.py`), `tools` (`ask_user.py:5`, `mcp.py:12`, `project.py:6`, `tasks.py:7`, `worktree.py:5`), and `task` (`runner.py:11`) to depend upward on `runtime`.
3. **`model / tools / permission -> context.config`**:
   - Stateless helpers (`ChildEnv`, `scrub_error_text`, `mask_url_password`, `is_placeholder_api_key`, `user_config_dir`, `PROJECT_DIR_NAME`) live in `context/config.py` instead of `config/` (`I=0.00`), pulling lower packages into `context`.

---

### S3: Complexity & Responsibility

#### Top Complex Functions (Cyclomatic Complexity)
| Rank | CC | Lines | Location | Symbol |
|---:|---:|---:|---|---|
| 1 | **323** | 984 | `src/penna/cli/app.py:1184` | `run_session` |
| 2 | **237** | 866 | `src/penna/runtime/subagent.py:634` | `agent_tool` (inner `run`: CC=221 / 812 lines) |
| 3 | **193** | 385 | `src/penna/cli/render.py:1656` | `handle` |
| 4 | **100** | 479 | `src/penna/cli/screen.py:1956` | `_bindings` |
| 5 | **83** | 128 | `src/penna/context/settings.py:260` | `_read_layer` |
| 6 | **74** | 196 | `src/penna/tools/tasks.py:280` | `task_tools` |
| 7 | **74** | 162 | `src/penna/cli/render.py:256` | `status_line` |
| 8 | **68** | 116 | `src/penna/model/client.py:923` | `_read` |
| 9 | **67** | 80 | `src/penna/task/store.py:358` | `update` |
| 10 | **66** | 113 | `src/penna/model/client.py:571` | `probe_engine` |
| 11 | **65** | 133 | `src/penna/model/pool.py:864` | `_select_and_reserve_auxiliary` |
| 12 | **60** | 122 | `src/penna/runtime/executor.py:519` | `_finish` |
| 13 | **59** | 153 | `src/penna/cli/commands.py:2162` | `cmd_model` |

#### Largest Files (God Modules)
1. `src/penna/cli/commands.py` — **4,818 LOC**
2. `src/penna/cli/screen.py` — **2,866 LOC**
3. `src/penna/context/plugins.py` — **2,400 LOC**
4. `src/penna/cli/app.py` — **2,209 LOC**
5. `src/penna/context/compact.py` — **2,175 LOC**
6. `src/penna/cli/render.py` — **2,040 LOC**
7. `src/penna/permission/engine.py` — **1,683 LOC**
8. `src/penna/model/pool.py` — **1,629 LOC**

#### High `LCOM4` Classes (`>= 5` methods)
- `Session` (`src/penna/context/session.py:347`): **LCOM4=7** (35 methods, 446 lines)
- `RuntimeServices` (`src/penna/runtime/agent.py:365`): **LCOM4=6** (13 methods)
- `ModelPool` (`src/penna/model/pool.py:536`): **LCOM4=3** (62 methods, 1,094 lines)
- `PermissionEngine` (`src/penna/permission/engine.py:1096`): **LCOM4=3** (38 methods, 561 lines)
- `TaskStore` (`src/penna/task/store.py:203`): **LCOM4=3** (23 methods, 303 lines)

---

### S4: Evolutionary Coupling (`src/penna/`, excluding `__init__.py`)

#### Top Churn Files in `src/penna/`
1. `src/penna/__init__.py` — 302 commits (version bumps / re-exports)
2. `src/penna/cli/commands.py` — 56 commits
3. `src/penna/cli/app.py` — 53 commits
4. `src/penna/runtime/loop.py` — 44 commits
5. `src/penna/context/config.py` — 38 commits
6. `src/penna/permission/engine.py` — 36 commits
7. `src/penna/runtime/agent.py` — 35 commits
8. `src/penna/cli/screen.py` — 32 commits
9. `src/penna/context/memory.py` — 28 commits

#### Top Cross-Package Temporal Coupling Pairs
| Co-changes | Coupling | File A | File B |
|---:|---:|---|---|
| 17x | 44.7% | `src/penna/cli/commands.py` | `src/penna/context/config.py` |
| 15x | 39.5% | `src/penna/cli/app.py` | `src/penna/context/config.py` |
| 11x | 52.4% | `src/penna/cli/commands.py` | `src/penna/context/settings.py` |
| 11x | 31.4% | `src/penna/cli/commands.py` | `src/penna/runtime/agent.py` |
| 10x | 37.0% | `src/penna/context/compact.py` | `src/penna/runtime/loop.py` |
| 9x | 42.9% | `src/penna/cli/app.py` | `src/penna/context/settings.py` |
| 8x | 66.7% | `src/penna/context/precompute.py` | `src/penna/runtime/loop.py` |
| 8x | 42.1% | `src/penna/cli/app.py` | `src/penna/runtime/subagent.py` |
| 7x | 100.0% | `src/penna/cli/commands.py` | `src/penna/config/sources.py` |
| 7x | 70.0% | `src/penna/cli/app.py` | `src/penna/runtime/agent_registry.py` |
| 7x | 63.6% | `src/penna/context/settings.py` | `src/penna/permission/trust.py` |
| 7x | 53.8% | `src/penna/cli/app.py` | `src/penna/runtime/events.py` |

---

### S5: Implicit Coupling

- **Scattered `os.environ` / `os.getenv` reads**: **39 sites** across 5 subpackages (`cli`: 19, `context`: 12, `tools`: 4, `model`: 2, `permission`: 2).
- **Private cross-module imports (`from ... import _xxx`)**: **15 sites** (`permission/engine.py`: 5, `tools/files.py`: 2, `tools/symbols.py`: 2, plus 6 single sites).
- **Non-constant runtime mutable globals**:
  - `src/penna/cli/completion.py:15` (`_scan_cache`)
  - `src/penna/config/defaults.py:190` (`_overrides`)
- **CI guardrail gap**: `tests/test_architecture_layers.py` currently verifies subpackage presence, disallowed suppressions, raw control chars, and E2E mock prohibition, but does **not** enforce import direction or cycle-freedom.

---

## Phase 2: Hotspot Ranking (`Severity x Churn`)

| Priority | Target | Churn | Structural Problem |
|---:|---|---:|---|
| **P1** | `src/penna/cli/commands.py` | 56 commits | 4,818 LOC monolith; heavy cross-package co-change with `config`/`settings`/`sources` |
| **P2** | `src/penna/cli/app.py` | 53 commits | 2,209 LOC; `run_session` **CC=323 / 984 lines**; high co-change with `runtime` & `context` |
| **P3** | `context/config.py` + `runtime/events,limits` boundary inversion | 38 commits (`config.py`) | Causes the **7-subpackage SCC** and `context -> cli` upward dependency; highest structural ROI per line changed |
| **P4** | `runtime/subagent.py` & `cli/render.py` | Active evolution | `agent_tool` **CC=237** (866 lines), `render.handle` **CC=193** (385 lines) |
| **P5** | `src/penna/cli/screen.py` | 32 commits | 2,866 LOC; `_bindings` **CC=100 / 479 lines** mixing transcript, controls, keymaps, and forms |

---

## Phase 3: S6 Target Boundaries & Phased Migration Plan

### Target Dependency Direction (Zero Subpackage Cycles)

```text
config / utils / core_primitives (events, limits, spinner_choices, env & scrubbing)   [I ≈ 0.00]
         ▲
   ┌─────┴──────┬───────────┐
 model       tools        task      [low I; zero dependency on runtime or cli]
   ▲            ▲           ▲
   └─────┬──────┴─────┬─────┘
     permission    context          [never imports cli]
         ▲            ▲
         └─────┬──────┘
            runtime                 [orchestrates loop, executor, subagent]
               ▲
              cli                   [outermost interface; strictly downward imports]
```

### Phased Migration Plan (One Change Kind per Batch)

1. **Batch 1 — Break `context -> cli` & core primitive inversions (S2)**:
   - Move `SPINNER_PRESET_CHOICES`, `THINKING_VISUAL_CHOICES`, and `validate_custom_frames` out of `cli/spinner.py` into `config/` (eliminates `context -> cli`).
   - Move stateless helpers (`ChildEnv`, `scrub_error_text`, `mask_url_password`, `is_placeholder_api_key`, `user_config_dir`) from `context/config.py` into `config/` or `utils/`.
   - Extract `runtime/events.py` and `runtime/limits.py` into a stable low-level core boundary (with backward-compatible re-exports during transition) so `model`, `tools`, and `task` no longer depend on `runtime`.
2. **Batch 2 — Feature-slice `cli/commands.py` (4,818 LOC, S3/S4)**:
   - Split by domain into `cli/commands/` (`model_cmd.py`, `settings_cmd.py`, `plugins_cmd.py`, `memory_cmd.py`, `session_cmd.py`, `registry.py`), keeping `cli/commands.py` as a thin compatibility facade until callers migrate.
3. **Batch 3 — Decompose `cli/app.py:run_session` (CC=323, S3)**:
   - Extract session bootstrap, runtime event bridge, turn dispatcher, and shutdown teardown into cohesive, independently testable units.
4. **Batch 4 — Converge S5 implicit coupling & add S8 CI guardrails**:
   - Converge scattered `os.environ` reads behind `config/` and replace the 15 cross-module `_private` imports with explicit public contracts.
   - Add AST dependency-direction and cycle-freedom checks to `tests/test_architecture_layers.py` (forbid `context -> cli` and new subpackage SCCs, with an explicit allowlist for any tracked exceptions).
