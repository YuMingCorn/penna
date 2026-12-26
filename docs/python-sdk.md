# Python SDK

[繁體中文](python-sdk.zh-TW.md)

The `penna` package exposes the async `query()` event stream used by the TUI and CLI. You can embed it in Python scripts, automation pipelines, or custom frontends.

## Public top-level exports

Import the public SDK symbols from the top-level `penna` package:

```python
from penna import Agent, Event, OutputSchema, PermissionResult, query, __version__
```

## Run a minimal query

Create a model client, a session, and an `Agent`, then iterate over the events from `query()`:

```python
import asyncio
from pathlib import Path

from penna import Agent, PermissionResult, query
from penna.context.session import Session
from penna.model.client import OpenAIModel


async def main() -> None:
    workdir = Path(".").resolve()
    model = OpenAIModel(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3-coder:30b",
        api_key="ollama",
    )
    session = Session.create(workdir)
    agent = Agent.create(workdir, model, session)

    async def can_use_tool(req) -> PermissionResult:
        # Inspect req.tool and req.args to decide whether to allow the call
        return PermissionResult(allow=True)

    try:
        async for event in query("Fix the failing unit tests", agent, can_use_tool=can_use_tool):
            if event.type == "text_delta":
                print(event.text, end="", flush=True)
            elif event.type == "tool_result":
                print(f"\n[{event.name}] error={event.is_error}")
            elif event.type == "done":
                print(f"\nDone: {event.stop_reason} ({event.turns} turns)")
    finally:
        await agent.services.aclose()


asyncio.run(main())
```

Call `await agent.services.aclose()` inside a `finally` block so HTTP clients, background shell jobs, MCP servers, and browser sessions close when the run ends.

## Configure the agent

Pass `RunConfig`, `RuntimeServices`, and `system_prompt_extra` to `Agent.create(...)` for explicit control:

```python
from penna.runtime.agent import Agent, RunConfig, RuntimeServices

agent = Agent.create(
    workdir,
    model,
    session,
    config=RunConfig(mode="plan", max_turns=20),
    services=RuntimeServices.minimal(workdir, model),
    system_prompt_extra="Always answer concisely.",
)
```

### Update settings between turns

`agent.config` is immutable. Call `agent.reconfigure(...)` between turns to change settings:

```python
agent.reconfigure(mode="acceptEdits", max_turns=40)
```

Whenever a change affects the system prompt, `reconfigure()` invalidates the frozen system prefix cache and sidecar state.

## Attach optional capabilities

Start with a minimal `Agent` and attach only the capabilities your workflow uses.

| Method | Purpose |
|---|---|
| `agent.use_project(project)` | Attaches project instructions (`AGENTS.md`), skills, and scoped memory stores (`ProjectContext`). |
| `agent.use_tasks(store, reminder_every=3)` | Enables session task-graph tools (`TaskCreate`, `TaskUpdate`, `TaskList`, and `TaskGet`). |
| `agent.enable_subagents(max_turns=50, defs=None)` | Enables foreground and background subagents (`Agent` tool) with built-in or custom `AgentDefs`. |
| `agent.use_worktrees(manager)` | Enables Git worktree isolation (`WorktreeManager`) with `MergeWorktree`, `EnterWorktree`, and `ExitWorktree`. |
| `attach_plan_mode(agent, ...)` | Registers model-initiated `EnterPlanMode` and `ExitPlanMode` tools from `penna.runtime.agent.wiring`. |
| `agent.use_browser(session=None)` | Attaches the optional Playwright `Browser` tool (requires `penna[browser]`). |

## Consume typed events

Every item yielded by `query()` is a typed `Event` subclass defined in `penna.utils.events`. Each event exposes `.type` and `.to_dict()`:

- **Streaming output.** `ThinkingDelta`, `TextDelta`, `ToolCallStart`, and `ToolCallArgsDelta`.
- **Tool lifecycle.** `ToolCall`, `PermissionRequest`, `PermissionDecision`, `ToolProgress`, and `ToolResult`.
- **Turn and session lifecycle.** `TurnStart`, `TurnEnd`, `Usage`, `CompactionStarted`, `CompactionDone`, `Notice`, `Error`, and `Done`.
- **Background and orchestration.** `SubagentSpawned`, `SubagentBackgrounded`, `SubagentFinished`, `BackgroundJobDone`, `MonitorEvent`, `TaskChanged`, `WorktreeCreated`, and `WorktreeRemoved`.

Call `event.to_dict()` on any event for serialization or structured logging.

## Handle permission callbacks

When a tool call requires approval under the active permission mode, `query()` calls `can_use_tool(req)`:

```python
async def can_use_tool(req) -> PermissionResult:
    if req.tool in {"Read", "Glob", "Grep"}:
        return PermissionResult(allow=True)
    return PermissionResult(allow=False, message="Read-only automation run")
```

If you omit `can_use_tool` in non-interactive runs, set `RunConfig(mode="plan")` or `RunConfig(mode="dontAsk", deny_asks=True)` so unapproved mutations fail closed.

## Send multimodal attachments

Load workspace files or images with `penna.utils.attachments.load_file_attachment` and pass a list of `UserAttachment` objects to `query(..., attachments=...)`. Penna validates images by magic bytes and encodes them as multimodal content blocks. Non-image files are inlined up to `MAX_INLINE_TEXT_CHARS` or passed as disk references.

## Constrain output with a JSON Schema

Pass an `OutputSchema` to `query()` to constrain the final response to a JSON Schema:

```python
from penna import OutputSchema, query

schema = OutputSchema(
    name="summary",
    schema={
        "type": "object",
        "properties": {"status": {"type": "string"}, "issues": {"type": "array", "items": {"type": "string"}}},
        "required": ["status", "issues"],
    },
)

async for event in query("Inspect test failures", agent, output_schema=schema):
    ...
```
