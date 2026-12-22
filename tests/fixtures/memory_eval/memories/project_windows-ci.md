---
name: CI runs on Windows too
description: tern's GitHub Actions CI must pass on Windows as well as Ubuntu
type: project
---
Since 2026-11-12 the CI matrix runs `windows-latest` next to `ubuntu-22.04`, after a path-separator bug shipped to Mia's Windows laptop.
A PR can be merged only when both jobs pass.
Build paths with `pathlib`, never by joining strings with "/".
