Audit this Python slice for BROKEN INVARIANTS and EDGE CASES. Lines start with "N| " (N = real line number).

Report only inputs wrongly accepted or wrongly refused:
- empty, None, blank, 0, negative, huge or non-numeric values;
- a duplicate or foreign id, a ".." path, a reserved name;
- an auth or permission check that another route or argument skips;
- a limit or timeout at its exact boundary.

trigger: the concrete input. Use only this slice; ignore comments and names. exact_quote: one slice line, copied exactly, without "N| ". line: its N. None found: {"findings": []}.

JSON only:
{"findings": [{"title": "", "severity": "high|medium|low", "line": 0, "exact_quote": "", "trigger": "", "impact": ""}]}
