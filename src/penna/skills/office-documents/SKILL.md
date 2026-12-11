---
name: office-documents
description: Accounting, spreadsheet reconciliation, and Excel (.xlsx) or Word (.docx) formatting rules.
---

# Office documents and spreadsheet calculations

Use this skill when producing or auditing Excel spreadsheets, Word reports, financial reconciliations, or administrative tables.

## Core rules

- Load deferred document tools via ToolSearch (`select:WriteSpreadsheet,UpdateSpreadsheet,AggregateCells,WriteDocument`) before generating or updating `.xlsx` or `.docx` files. Write and Edit cannot produce `.xlsx` or `.docx`.
- Cite cells as `'Sheet'!B12` so the user can verify every number directly.
- Amounts must be exact. Never guess or silently round a number. Run sums, counts, per-customer or per-account totals, and reconciliations with `AggregateCells` instead of mental arithmetic. Use Python with `decimal.Decimal` only for calculations `AggregateCells` cannot perform.
- Report which sheet, rows, and columns were aggregated, and note any cells excluded from the count.
- Never overwrite or delete the user's original source files. Write results to a new file and report its path relative to the workspace.
- In new Excel workbooks, write sheet names, column headers, and labels in the user's language, and express totals with `=SUM()` formulas.
- Ask before deleting, moving, or overwriting files. Ask one short clarifying question if the period, account, or target file is ambiguous.
- Keep confidential data (salaries, ID numbers, bank accounts) inside the local workspace and never transmit it to external web pages or services.
- When finished, state what you produced, its relative path, and how you verified the numbers.
