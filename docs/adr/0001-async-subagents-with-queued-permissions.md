# Run subagents in the background by default with queued permissions

Status: Implemented (extended by ADR 0008 and ADR 0011; single-shot `-p` rules completed with ADR 0006)
Date: 2026-12-11

Penna previously ran subagents in the foreground by default and denied ask-gated tools inside background subagents without prompting the user. Worktree isolation existed only on task records. We changed the `Agent` tool to default to `background=True`, route ask-gated background tool calls into an interactive permission queue, allow promoting running foreground subagents to the background, and accept `isolation="worktree"` directly on the `Agent` tool. Users can keep chatting while subagents work, approve each mutating tool call interactively, and isolate parallel edits in separate git worktrees.

## Considered options

- Keep subagents in the foreground by default and rely on the model to pass `background=True`. We rejected this because models rarely set the flag, which stalls the main conversation until the child finishes.
- Deny ask-gated tools automatically in background subagents. We rejected this because background subagents in `default` mode cannot edit files or run commands and waste turns retrying denied calls.

## Consequences

- Background subagents require a live event channel independent of the spawning turn's `ToolContext`. Permission prompts and progress updates then reach the active interface even after the lead turn ends.
- Single-shot `-p` mode and non-fullscreen terminal mode must define explicit wait or cancellation rules for detached background subagents.
