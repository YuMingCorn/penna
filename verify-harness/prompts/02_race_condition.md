Audit this Python slice for RACE CONDITIONS. Lines start with "N| " (N = real line number).

Report only:
- check-then-act: a check, then an await or thread switch, then a write trusting the old check;
- unlocked read-modify-write of a shared file, dict or counter;
- a lock held across slow I/O, or locks taken in different orders;
- a shared object changed by two coroutines or threads.

trigger: the two actors and their interleaving. Use only this slice; ignore comments and names. exact_quote: one slice line, copied exactly, without "N| ". line: its N. None found: {"findings": []}.

JSON only:
{"findings": [{"title": "", "severity": "high|medium|low", "line": 0, "exact_quote": "", "trigger": "", "impact": ""}]}
