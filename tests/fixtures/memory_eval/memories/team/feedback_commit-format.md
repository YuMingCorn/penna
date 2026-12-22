---
name: Team commit message format
description: Team rule for commit messages, Conventional Commits with a scope, in English, with the issue number
type: feedback
---
All commits in tern and tern-bench use Conventional Commits with a scope, for example `fix(parser): keep nested JSON args`.
The subject is English, imperative, and under 72 characters; the body says why.
Put the issue in the footer (`Refs #123`) when one exists.
**Why:** the team generates release notes from commit subjects.
**How to apply:** check every commit message against this format before committing.
