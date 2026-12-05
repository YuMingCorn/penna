---
name: Bash tool paths and quoting on Windows
description: How to write paths and quote arguments for the Bash tool on Windows, where it runs Git Bash
type: reference
---
On Windows the Bash tool runs Git Bash, not cmd or PowerShell.
Write paths with forward slashes, as `C:/Users/...` or `/c/Users/...`, and wrap any path that has spaces in single quotes.
Inside heredocs and inline Python, use the `C:/...` form, because Git Bash converts paths only in plain command arguments.
