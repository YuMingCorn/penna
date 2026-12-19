# Make execution tracing opt-in and project traces into SFT and ATIF exports

Status: Implemented
Date: 2026-12-19

Penna previously enabled full **Execution Trace** recording (`src/penna/runtime/trace.py`) unconditionally for every persisted session, writing unredacted prompts, tool schemas, and up to 500 MiB tool outputs to disk with no opt-in switch, while exporting only per-call OpenAI SFT records. We decided to separate always-on session recovery (`Session` WAL) from opt-in **Execution Trace** capture (`trace_enabled = false` by default, enabled via `--trace`, user config `trace_enabled = true`, or mid-session `/trace`, stored under the user-scoped workspace trace directory), keep one lossless raw trace as the single source of truth, and project it downstream into two standard **Training Trajectory** formats: `sft` (filtered OpenAI Chat JSONL) and `atif` (Harbor ATIF v2.0 NDJSON for RL and evaluation) with secret redaction enforced at the export boundary.

## Considered Options

- **Keep tracing always on for every session.** Rejected because everyday coding sessions do not need multi-megabyte unredacted raw trace archives on disk, and opt-in recording makes privacy and disk boundaries explicit while `Session` WAL continues guaranteeing `/resume`, `/rewind`, and crash recovery.
- **Write separate SFT and RL formats directly during runtime execution.** Rejected because SFT (filtered linear chat) and RL (full rollouts with failures, compaction boundaries, subagent links, optional TITO token IDs/logprobs, and verifier signals) require incompatible views of the same run. Following the industry "store once, project downstream" pattern (Harbor ATIF v2.0, OpenHands EventStream, Agent-Lightning) avoids duplicating runtime I/O and lets future exporters evolve without changing the agent loop.
- **Support many bespoke training formats (ShareGPT, SWE-agent `.traj`, Parquet) inside Penna.** Rejected to prevent schema sprawl. OpenAI Chat JSONL (`sft`) covers mainstream SFT trainers, while Harbor ATIF v2.0 (`atif`) is the open interchange format for multi-turn agentic RL and evaluation.

## Consequences

- `Config.trace_enabled` defaults to `False` (`--trace` enables it for a single invocation; `trace_dir` remains `"user"` by default under `~/.penna/projects/<sanitized-workdir>/traces/<run-id>/`).
- `Trace` v2 records explicit `parent_agent` / `parent_tool_call_id` on child subagent events, normal `finish_reason` across OpenAI, Anthropic, and Gemini providers, and reserves optional `tito` (`prompt_token_ids`, `completion_token_ids`, `logprobs`) and `verifier_signal` (`passed`, `score`, `source`) fields for future RL backends without changing current runtime behavior.
- Raw local traces stay lossless on disk, while `penna trace export --format sft|atif` (single trace or directory batch) and the zero-argument interactive `/trace` command enforce full secret redaction (`redact_secrets`) by default.
