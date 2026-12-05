---
name: Missing DONE event in llama-server streams
description: Open bug where llama-server streams sometimes end without the final DONE event
type: project
---
Open since 2026-12-01 (issue #87): llama-server streams sometimes close without `data: [DONE]`.
tern currently treats a clean EOF as the end of the stream.
Do not add retries to hide it; Wei-Ting wants the root cause found first (suspect: the server's `--timeout` flag).
