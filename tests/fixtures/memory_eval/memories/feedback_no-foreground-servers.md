---
name: Launching things that keep running
description: How the agent should launch anything that keeps running
type: feedback
---
Start llama-server, vLLM or `textual run --dev` with `run_in_background` (or `nohup ... &` on Linux), never as a foreground Bash command.
A foreground llama-server froze the agent session twice in November.
**Why:** a server never exits, so a foreground tool call never returns.
**How to apply:** start it in the background, then poll its /health URL until it answers ok.
