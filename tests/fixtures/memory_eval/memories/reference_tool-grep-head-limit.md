---
name: Grep tool head_limit and output modes
description: How to use the Grep tool's head_limit and output_mode on large result sets
type: reference
---
Grep returns at most 250 result lines by default (`head_limit`); pass `head_limit: 0` only when you need every match.
For a quick size check, run `output_mode: "count"` first, then narrow with `glob` or `type`.
Page through results with `offset`: `offset: 250, head_limit: 250` returns the next page.
