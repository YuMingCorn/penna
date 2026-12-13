# Unify task ownership handoff, subagent control, and worktree isolation

Status: Implemented (extends ADR 0001 and ADR 0004; refined by ADR 0011)
Date: 2026-12-11

Dogfooding traces revealed three colliding models across planning tasks, background subagents, and git worktrees: lead-claimed `Tasks` locked out delegated `Background Subagents` in the same OS process, no model-callable tool existed to inspect or stop running `Background Subagents` (causing models to call `KillShell` on `task_N` handles), and separate `Agent` vs `Task` worktree lifecycles left 0 of 26 subagents using `Worktree Isolation` and prevented `MergeTaskWorktree` from merging agent worktrees. We decided to separate `Task`, `Background Subagent`, and `Background Shell Job` cleanly in the domain model, extend `Agent` with an optional `action` parameter (`spawn` by default, plus `status` and `stop`), allow parent-to-child `Task` ownership handoff and completion while preserving cross-agent collision guards, set `Agent` `isolation` to `auto` by default, and replace `MergeTaskWorktree` with a unified ask-gated `MergeWorktree`.

## Considered options

- Add separate top-level tools (`SubagentStatus`, `StopSubagent`, `MergeAgentWorktree`) or route `task_N` cancellation through `KillShell`. We rejected extra top-level tools to avoid action-space bloat on local models (ADR 0004), and we rejected overloading `KillShell` because `Background Shell Jobs` (`bg_N`) and `Background Subagents` have distinct lifecycles and cleanup rules.
- Force `isolation="worktree"` unconditionally on every subagent spawn in git repositories, even when the main working tree has uncommitted edits. We rejected blind worktree creation on dirty trees because a fresh git worktree branches from `HEAD` and silently hides uncommitted parent changes; `isolation="auto"` instead isolates automatically on clean git trees and warns on dirty trees so lead or the user can commit or share intentionally.
- Remove `Task` ownership checks altogether. We rejected removing ownership guards because unrelated concurrent subagents still need protection against racing on the same `Task`.

## Consequences

- Extending `Agent` with `action="spawn" | "status" | "stop"` keeps existing `Agent(prompt=...)` calls backward-compatible without increasing the active tool count, while `KillShell` stays scoped strictly to `Background Shell Jobs` (`bg_N`).
- `Worktree Isolation` becomes a single lifecycle shared by `Agent` and `Task`, and `MergeWorktree` merges any completed worktree branch under explicit user approval.
- `Task` state transitions recognize explicit owner assignment and parent-child delegation so subagents spawned by `lead` can update and complete their assigned `Tasks` without hitting same-PID owner deadlocks.
- Refined by ADR 0011: the domain model splits `Subagent`, `Foreground Subagent`, `Background Subagent`, and `Named Agent` in `GLOSSARY.md`; read-only built-in roles (`Explore`, `Plan`) skip worktree creation; `Agent(action="spawn")` accepts optional `task_id` for spawn-time `Task` context and ownership handoff; and foreground `isolation="worktree"` spawns run concurrently instead of serializing.
