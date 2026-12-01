# GIGA_Harness documentation index

Use this index to find the right document for your task. When two documents disagree, treat [status.md](status.md) and the source code as authoritative.

## Documents by task

| Goal | Document | Mode | Source of truth |
|---|---|---|---|
| Read the Traditional Chinese overview | [../README.zh-TW.md](../README.zh-TW.md) | Overview and How-to | `README.md` |
| Install on Windows, build `.exe`/wheel, and configure IP or API key | [SETUP_AND_DISTRIBUTION.md](SETUP_AND_DISTRIBUTION.md) | How-to | `cli.py`, `settings.py`, `scripts/install_windows.ps1` |
| Install, configure, and run CLI commands or Python API | [../agent_harness/README.md](../agent_harness/README.md) | How-to and Reference | `commands.py`, `.env.example` |
| Understand package layers, imports, and data flow | [ARCHITECTURE.md](ARCHITECTURE.md) | Explanation | `agent_harness/` imports |
| Check exact implemented behavior and current test counts | [status.md](status.md) | Reference | `status.md` and code |
| Trace state transitions for loop, permissions, and tasks | [statechart.md](statechart.md) | Reference | `loop.py`, `permissions.py`, `team.py`, `tasks.py` |
| Review original design goals and milestone history | [design.md](design.md) | Explanation | Historical record |
| Look up canonical project terms | [../CONTEXT.md](../CONTEXT.md) | Reference | `CONTEXT.md` |
| Read why a major architectural trade-off was made | [adr/](adr/) | Explanation | One ADR per decision |
| Run manual verification against a live model | [../agent_harness/demos/](../agent_harness/demos/) | Tutorial | One demo per milestone |

## Architecture decision records

| ADR | Decision |
|---|---|
| [0001-async-generator-core-without-langgraph.md](adr/0001-async-generator-core-without-langgraph.md) | Hand-written async generator loop instead of LangGraph. |
| [0002-terminal-react-renderer.md](adr/0002-terminal-react-renderer.md) | Pure-Python four-layer terminal React renderer (`agent_harness/tui/`) instead of Node/Ink. |
| [0003-live-status-line.md](adr/0003-live-status-line.md) | Single-line carriage-return status bar without Rich Live or a second stdin thread. |

## Maintenance rules

1. Update [status.md](status.md) whenever you change runtime behavior, stop reasons, defaults, or event fields. Record deviations from [design.md](design.md) in `status.md` section 4 instead of rewriting historical decisions.
2. When you add a module, tool, or event, update [ARCHITECTURE.md](ARCHITECTURE.md) and [status.md](status.md). When you add a slash command, register it in both `COMMANDS` and `HANDLERS` in `agent_harness/commands.py` so `test_commands.py::test_help_lists_every_handler` passes.
3. Keep all counts reproducible. Regenerate test counts with `python -m pytest agent_harness/tests -q`.
4. Write diagrams in Mermaid so GitHub and VS Code render them directly.
