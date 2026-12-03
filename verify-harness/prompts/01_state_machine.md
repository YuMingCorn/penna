Audit this Python slice for STATE MACHINE defects. Lines start with "N| " (N = real line number).

Report only:
- a status or flag set without checking its current value (illegal transition);
- an event silently ignored, or overwriting a newer state;
- an intermediate state (running, in_progress, pending future) never reset after error, cancel or crash;
- two fields that can contradict each other.

trigger: the steps that reach it. Use only this slice; ignore comments and names. exact_quote: one slice line, copied exactly, without "N| ". line: its N. None found: {"findings": []}.

JSON only:
{"findings": [{"title": "", "severity": "high|medium|low", "line": 0, "exact_quote": "", "trigger": "", "impact": ""}]}
