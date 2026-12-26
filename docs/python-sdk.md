# Python SDK

[繁體中文](python-sdk.zh-TW.md)

The `penna` package exposes the same async `query()` event stream that powers the TUI and CLI, so you can embed penna inside Python scripts, automation pipelines, or custom frontends.

## Public top-level exports

```python
from penna import Agent, Event, OutputSchema, PermissionResult, query, __version__
```

---

## Minimal example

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
        # Inspect req.tool / req.args and decide whether to allow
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

Always call `await agent.services.aclose()` in a `finally` block to cleanly close HTTP clients, background shell jobs, MCP servers, and browser sessions.

---

## Configuring the agent

`Agent.create(...)` accepts optional keyword arguments for full control:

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

### Updating settings between turns

`agent.config` is frozen; update it safely with `agent.reconfigure(...)`:

```python
agent.reconfigure(mode="acceptEdits", max_turns=40)
```

`reconfigure` automatically invalidates the frozen system prompt cache or sidecar state whenever a prompt-affecting setting changes.

---

## Attaching optional capabilities

Start minimal and attach only the modules your workflow needs:

| Method | Purpose |
|---|---|
| `agent.use_project(project)` | Attach project instructions (`AGENTS.md`), skills, and scoped memory stores (`ProjectContext`). |
| `agent.use_tasks(store, reminder_every=3)` | Enable session task-graph tools (`TaskCreate`, `TaskUpdate`, `TaskList`, `TaskGet`). |
| `agent.enable_subagents(max_turns=50, defs=None)` | Enable foreground and background subagents (`Agent` tool) with built-in or custom `AgentDefs`. |
| `agent.use_worktrees(manager)` | Enable git worktree isolation (`WorktreeManager`) with `MergeWorktree`, `EnterWorktree`, and `ExitWorktree`. |
| `attach_plan_mode(agent, ...)` | Register model-initiated `EnterPlanMode` and `ExitPlanMode` tools (`penna.runtime.agent.wiring`). |
| `agent.use_browser(session=None)` | Attach the optional Playwright `Browser` tool (requires `penna[browser]`). |

---

## Consuming typed events

Every item yielded by `query()` is a typed `Event` subclass (see `penna.utils.events`) with `.type` and `.to_dict()`:

- **Streaming output:** `ThinkingDelta`, `TextDelta`, `ToolCallStart`, `ToolCallArgsDelta`
- **Tool lifecycle:** `ToolCall`, `PermissionRequest`, `PermissionDecision`, `ToolProgress`, `ToolResult`
- **Turn & session lifecycle:** `TurnStart`, `TurnEnd`, `Usage`, `CompactionStarted`, `CompactionDone`, `Notice`, `Error`, `Done`
- **Background & orchestration:** `SubagentSpawned`, `SubagentBackgrounded`, `SubagentFinished`, `BackgroundJobDone`, `MonitorEvent`, `TaskChanged`, `WorktreeCreated`, `WorktreeRemoved`

For serialization or logging, call `event.to_dict()` on any event.

---

## Permission callback (`can_use_tool`)

When a tool call requires user approval under the active permission mode, `query()` invokes your `can_use_tool(req)` callback:

```python
async def can_use_tool(req) -> PermissionResult:
    if req.tool in {"Read", "Glob", "Grep"}:
        return PermissionResult(allow=True)
    return PermissionResult(allow=False, message="Read-only automation run")
```

If you omit `can_use_tool` in non-interactive runs, use `RunConfig(mode="plan")` or `RunConfig(mode="dontAsk", deny_asks=True)` so unapproved mutations fail closed.

---

## Multimodal attachments

Pass a list of `UserAttachment` objects (`penna.utils.attachments.load_file_attachment`) to `query(..., attachments=...)` to include images or workspace files in a user turn. Images are validated by magic bytes and encoded as multimodal content blocks; non-image files are inlined within `MAX_INLINE_TEXT_CHARS` or referenced safely on disk.

## Structured JSON output (`output_schema`)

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
