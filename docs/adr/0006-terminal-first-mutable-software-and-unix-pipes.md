# Keep Penna terminal-first with five bounded extension surfaces and Unix pipes

Status: Implemented (extends ADR 0002; closes ADR 0001 `-p` detached-subagent consequence)
Date: 2026-12-11

Penna is built as terminal-native mutable software that teams adapt to their own engineering and research workflows without migrating into a proprietary IDE or overriding core harness rules (extending ADR 0002). We decided to structure all customization around an always-on context layer (`AGENTS.md` and `Memory Store`) plus exactly five orthogonal extension surfaces: CLI, Hooks, Skills, MCP, and Subagents. We also designate full Unix pipe composability, including piped `stdin` support for `-p` single-shot mode and consistent structured `json` and `stream-json` output contracts, as a first-class architectural requirement.

## Considered options

- Build a first-party IDE plugin or custom GUI editor shell around Penna. We rejected IDE lock-in because the terminal is the native, composable environment shared across software engineering, paper research, and shell automation.
- Open arbitrary runtime extension points such as project-level `SYSTEM.md` overrides or repository-supplied Python plugins. We rejected these because they break KV-cache prefix reuse, weaken workspace trust isolation, and duplicate capabilities already covered cleanly by the five bounded surfaces.

## Consequences

- Each customization surface owns one non-overlapping axis: CLI for terminal entry and Unix piping, Hooks for deterministic lifecycle gates, Skills for on-demand procedural workflows, MCP for external tools and data sources, and Subagents for isolated context windows and git worktrees. Always-on project rules and durable facts remain in `AGENTS.md` and `Memory Store`.
- Follow-up implementation must extend CLI entry handling so `-p` consumes piped `stdin` and `--output-format` behaves consistently across non-interactive invocations.
- New extension requests that do not fit these five surfaces or always-on context require a separate architectural decision before adding core complexity.
