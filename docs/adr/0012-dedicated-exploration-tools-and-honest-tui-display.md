# Keep dedicated exploration tools and honest Bash display in TUI

Status: Implemented (extends ADR 0004 and ADR 0010; 2026-12-18 `Read` coalescing amendment)
Date: 2026-12-13 (amended 2026-12-18)

Local and frontier models frequently fall back to `Bash` commands such as `cat`, `head`, `find`, `grep`, `Get-Content`, `Get-ChildItem`, and `Select-String` when exploring a repository, especially when `bash_tools()` is registered before `file_tools()` and the PowerShell prompt snippet teaches shell read/search equivalents. Meanwhile, raw `Read`, `Glob`, and `Grep` cards in the TUI showed truncated raw lines rather than compact semantic summaries.

We keep `Read`, `Glob`, and `Grep` as dedicated first-class tools rather than collapsing to a Shell-First architecture, because structured schemas enforce deterministic read-only permission checks, workspace path guards, line-range paging, duplicate-read suppression, and output compaction/budget bounds that shell pipelines cannot guarantee (ADR 0004). To strengthen model guidance without weakening shell reliability, we register `file_tools()` before `bash_tools()`, add explicit negative constraints to the `Bash` tool description, and remove read/search cmdlet examples from the PowerShell prompt guidance. In the TUI, `Bash` cards stay honest and display the actual command and output without Codex-style disguise, while `Glob`, `Grep`, and `Read` gain compact headers and single-card semantic summaries without multi-card grouping. `src/penna/permission/bash_policy.py`, raw model-facing tool outputs, and `JsonOutput` event schemas remain untouched.

## Considered options

- Collapse to a Shell-First toolset by removing or demoting `Read`, `Glob`, and `Grep` behind `Bash`. We rejected this because shell commands lack typed schemas for deterministic read-only permission checks, path boundary validation, line-range paging, duplicate-read suppression, and bounded compaction across Windows PowerShell and POSIX shells.
- Translate `Bash` commands in the TUI into synthetic `Read`, `Glob`, or `Grep` cards (Codex-style disguise). We rejected command disguise because hiding the real shell invocation breaks auditability during permission review (ADR 0010) and misleads users debugging shell quoting, pipes, or platform behavior.
- Hard-block shell read/search commands (`cat`, `grep`, `rg`, `find`, `Get-Content`, `Select-String`, `Get-ChildItem`) inside `src/penna/permission/bash_policy.py`. We rejected hard blocks because legitimate pipelines, log inspection, and diagnostic shell invocations still need those commands, and tightening the read-only policy creates unnecessary refusal loops.
- Fold consecutive `Read`, `Glob`, and `Grep` calls into multi-card exploration groups in the TUI. We rejected multi-card grouping because merged groups complicate card identity, `Ctrl+O` expansion, `Transcript.hold_top()` scroll stability, and `AgentCard` child rendering for minimal gain over single-card semantic summaries.

## Consequences

- `src/penna/tools/__init__.py` registers `file_tools()` before `bash_tools()` in `default_tools()` so dedicated exploration tools appear first in the active tool schema list.
- `src/penna/tools/bash.py` adds explicit negative constraints to the `Bash` tool description directing file reading, globbing, and content search to `Read`, `Glob`, and `Grep`.
- `src/penna/context/prompt.py` cleans `_PS_COMMON` in PowerShell shell guidance so it no longer teaches `Get-ChildItem`, `Get-Content`, or `Select-String` as substitutes for dedicated exploration tools.
- `src/penna/cli/tui_state.py` and `src/penna/cli/render.py` add compact headers and single-line semantic summaries for `Glob`, `Grep`, and `Read` cards (keeping raw red error output whenever a call fails), mark semantic-collapsed cards as expandable on `Ctrl+O` even for 1 to 3 raw lines, keep `Bash` rendering honest, and omit `Ctrl+O` hints in `--no-tui` inline mode while printing the semantic summary plus bounded preview.
- `docs/tui-interaction-spec.md` documents the single-card semantic summary, `Ctrl+O` expansion, `--no-tui`, honest `Bash`, and `AgentCard` child rules in section 7.1.
- `src/penna/permission/bash_policy.py`, raw model-facing tool output strings, `JsonOutput` event schemas, and `GLOSSARY.md` stay untouched.
- **2026-12-18 amendment (aligned with `docs/TUI_DESIGN_SYSTEM.md` §4.1):** Consecutive lead `Read` calls are coalesced by default (`coalesce_consecutive_reads = True`) in fullscreen card mode (`src/penna/cli/render.py`) to reduce vertical transcript noise while preserving `Ctrl+O` expansion, honest `Bash` rendering, and ungrouped single-card semantic summaries for `Glob` and `Grep`.
