---
name: Qwen3 sampling settings
description: Sampling parameters to use with Qwen3 in agent runs; greedy decoding is not allowed
type: feedback
---
For Qwen3 in thinking mode use temperature 0.6, top_p 0.95, top_k 20, as the model card recommends.
Do not use temperature 0 (greedy decoding).
**Why:** on 2026-11-08 greedy decoding caused endless repetition loops in long tool-calling runs.
**How to apply:** these are the defaults in `tern/llm/params.py`, and eval runs use the same values.
