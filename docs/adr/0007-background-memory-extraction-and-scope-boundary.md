# Run background memory extraction with zero tool access and scope-gated writes

Status: Implemented (builds on ADR 0005 deterministic security boundaries)
Date: 2026-12-11

Penna previously relied entirely on model-initiated `Write` and `Edit` calls to populate its `Memory Store`, which caused durable workflow decisions and project state to be dropped unless the user manually asked the agent to consolidate memories at session end. We decided to add an automated background `Memory Extraction` pass triggered at deterministic boundaries (incremental turn-batch or idle watermarks, pre-compaction, and session end), executed on an existing `classifier` or `compact` `Role Route` with zero tool-execution capability. The extractor emits structured memory operations written strictly through `write_memory_checked` with SHA-256 `Memory Hash Manifest` verification into the current project's `Memory Store`, routes cross-project user-scope memory candidates through explicit user confirmation, and stays disabled by default in single-shot `-p` headless mode.

## Considered options

- Keep memory writes strictly explicit via prompt instructions and a manual wrap-up command. We rejected explicit-only writes because dogfooding traces showed models repeatedly forgetting to persist session outcomes until prompted manually by the user.
- Give a background memory agent full file or shell tools and allow silent writes to both project and user `Memory Stores`. We rejected tool-bearing extractors and silent user-scope writes because an untrusted project transcript could poison cross-project user memories or execute unintended side effects, violating ADR 0005.
- Introduce a mandatory new `memory` `Role Route` before extraction can run. We rejected a mandatory new route to avoid extra model-pool setup friction when `classifier` and `compact` routes already exist.

## Consequences

- Project-scope `Memory Store` updates occur asynchronously without blocking user input or executing shell/file tools, while cross-project user-scope memory retains its prompt-injection confirmation boundary.
- Automated extraction uses deterministic message-watermark tracking so turns are not re-extracted redundantly, and newly written memories are surfaced via turn notices rather than mutating the active session's static system prompt prefix.
- Single-shot `-p` scripts remain deterministic and side-effect-free with respect to memory unless explicitly opted in.
