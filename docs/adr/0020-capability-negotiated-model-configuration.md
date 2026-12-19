# Capability-negotiated model configuration and constrained TUI controls

Status: Implemented (2026-12-19; extends ADR 0009 and ADR 0014)
Date: 2026-12-19

Model generation settings in Penna were split across `/config` and `/model`. Global `/config` exposed `context_tokens` and ten **Decoding Parameters** even though each **Model Node** supports a different parameter set, while `NodeForm` hid per-node sampling and required raw text entry for numeric values. At the same time, `/memory` required users to retype raw filenames and scope flags from terminal output.

We consolidate model-specific parameters under `/model`, resolve runtime settings through capability negotiation without mutating persisted config files, move low-level `precompute` compaction tuning keys to `Constants`, and standardize interactive TUI settings on constrained input controls (**Stepped Slider**, **Option Picker**, and **Stepper**) plus an interactive `/memory` panel.

## Considered options

- Write probed **Server Capabilities** (`n_ctx`, `total_slots`, and llama.cpp `/props` `default_generation_settings`) back into `settings.json`. We rejected write-back persistence because restarting an inference server with a larger context window or more slots would stay pinned to stale values on disk.
- Add a `/model set <node> <key> <value>` CLI subcommand for editing **Decoding Parameters**. We rejected raw key-value CLI flags because users should not memorize parameter names or valid ranges; interactive panels under ADR 0009 already expose valid options directly.
- Add a nested second tab inside `NodeForm` for **Decoding Parameters**. We rejected nested tabs because `SettingsPanel` already uses `Tab` for top-level tabs (`Models`, `Config`, `Constants`), which creates focus ambiguity. A single collapsible row inside `NodeForm` uses only `j`/`k` and `Enter`.
- Keep low-level `precompute` compaction thresholds (`compact_swap_cap_tokens`, `compact_shard_min_tokens`, `compact_user_messages_budget`) and legacy `memory_select` in the daily `/config` tab. We rejected keeping them there because they clutter routine settings; the three `precompute` knobs move to `Constants` with plain descriptions and `memory_select` hides from the UI while retaining silent load compatibility.

## Consequences

- **Runtime reconciliation, never write-back**: **Health Probe** populates ephemeral **Server Capabilities** (including read-only `default_generation_settings` from llama.cpp `/props`) and **Observed State** (live free slots, latency, and HTTP 400 `rejected_params`). Penna computes **Effective Configuration** at runtime by clamping user overrides against server limits and filtering unsupported parameters. Leaving a field at `auto` omits it from the HTTP payload so the backend uses its own default.
- **Single capability table for UI and transport**: One capability resolver maps `(provider, dialect, model_name, probe, rejected_params)` to supported **Decoding Parameters** and allowed `effort` levels. `NodeForm` renders only supported controls inside its collapsible decoding section, and request builders filter payloads with the same table while keeping HTTP 400 `rejected_params` as fallback for generic endpoints.
- **Clean `/config` vs `/model` boundary**: `/config` hides `context_tokens`, the ten **Decoding Parameters**, legacy `memory_select`, and the three moved `precompute` keys from its UI while preserving silent backward-compatible reads from existing `settings.json` files and environment variables as node fallbacks. `auto_memory` becomes an explicit toggle in `/config`.
- **Constrained TUI controls across panels**: Bounded ordered settings (`effort`, `temperature`, `top_p`, `min_p`, `presence_penalty`, `repetition_penalty`, `context_tokens`, `thinking_display`, `compact_threshold`, `compact_clear_ratio`, `compact_precompute_ratio`, `compact_keep_recent`, `repetition_max_repeats`, `spinner_interval_ms`) use a shared **Stepped Slider** under ADR 0009 two-step editing (`Enter` to activate, `←`/`→` or `h`/`l` to step, `Enter` to save, `Esc` to cancel). `/memory` opens an interactive list panel in TUI mode (`Enter` to view, `d` with `y`/`n` confirmation to delete, `v`/`r`/`c` for verify, rehash, and consolidate) while keeping non-interactive table output for `-p` runs.
