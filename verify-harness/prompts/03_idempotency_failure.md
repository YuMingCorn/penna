Audit this Python slice for FAILURE and IDEMPOTENCY defects. Lines start with "N| " (N = real line number).

An external call may fail (a) before sending, (b) after success, before the reply, (c) by a kill right after. Report only:
- a retry that repeats a side effect;
- a failure between two writes that leaves them inconsistent;
- an exception swallowed so the caller sees success;
- a temp or half-written file left behind.

trigger: a/b/c and steps. Use only this slice; ignore comments and names. exact_quote: one slice line, copied exactly, without "N| ". line: its N. None found: {"findings": []}.

JSON only:
{"findings": [{"title": "", "severity": "high|medium|low", "line": 0, "exact_quote": "", "trigger": "", "impact": ""}]}
