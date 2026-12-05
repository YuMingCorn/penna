---
name: Own tool-call parser for Qwen
description: Why tern parses Qwen tool calls itself instead of using vLLM's built-in parser
type: project
---
Since 2026-11-20 tern parses Qwen's `<tool_call>` blocks itself in `tern/llm/toolparse.py`, and vLLM runs without `--tool-call-parser hermes`.
vLLM's parser dropped arguments that contained nested JSON objects.
Re-test vLLM's parser after each vLLM upgrade; switch back only if nested arguments survive.
