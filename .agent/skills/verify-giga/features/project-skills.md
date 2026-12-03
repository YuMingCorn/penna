# Project skills

A project skill is a folder `.agent/skills/<name>/SKILL.md` with frontmatter (`name`, `description`) and a body of rules. Giga lists the skill names and descriptions in the system prompt inside `<available-skills>`. The model loads the full text with the `Skill` tool before it does a task the skill covers. A skill matters only when its rules cannot be guessed, so the eval skills contain arbitrary tokens.

## Sub-features

- `skill-discover` loads skills from three roots, lowest priority first: folders listed in settings `skillPaths` (user, project, local or managed settings), `<home>/.agent/skills`, and `<workdir>/.agent/skills`. For one name the higher root wins. A folder whose name starts with `.` is skipped. `name` falls back to the folder name; a skill without a `description` is skipped with an error note.
- `skill-load` is the `Skill` tool call (one argument, `name`). It returns a `Base directory for this skill: ...` header and then the skill body, or `Error: unknown skill '<name>'. Available: ...`. The log also gets a `SkillLoaded` event with `via` `tool` (or `slash` for `/<name>`).
- `skill-slash`: a prompt that starts with `/<skill name>` (also with `-p`) puts the skill body into the user message itself, so clearing old tool outputs cannot remove it. Built-in commands win over a skill of the same name. Other slash text in `-p` reaches the model unchanged.
- `skill-requirements`: frontmatter `platforms` (windows, macos, linux, posix) and `requires-tools` (giga tool names) leave a skill out of `<available-skills>` when they do not match. The skill can still be loaded with `/<name>`.
- `skill-follow` (task `use_skill`) asks for a release note and never mentions skills. The artifact must follow the rules of the skill `release-notes`.
- `skill-isolation` keeps the real home folder out of the run, so personal skills cannot leak in.

## How to get to it (user POV)

- Put `SKILL.md` in `.agent/skills/<name>/` in the project (it is not ignored by `.gitignore` as `.agent/skills/` is re-included in the repo itself).
- Ask for a task the skill description covers. The model decides whether to load it.
- Put personal skills in `~/.agent/skills` (the harness hides these on purpose), or list shared folders in settings `skillPaths`.
- Install or remove skills with `giga skills add <source> [name...]` and `giga skills remove <name>`; list them with `giga skills` or `/skills`, show one with `/skills <name>` (not covered by the harness).

## Driving it with verify_giga

Preconditions:

- `doctor` printed `DOCTOR OK`, including `no personal skill visible`.
- The temp repo holds two skills: `release-notes` (entry format `- [RN-K7Q2] <summary> (team: orbit-7)` in `RELEASES.md`, last line exactly `signed-off: skill-9F2K`, never `CHANGELOG.md`) and `db-migration` (a distractor).

- **Real model.** Run `eval --config <cfg> --tasks use_skill --trials 3`. Pass means `RELEASES.md` has only well-formed entries (one mentions 30), ends with the sign-off line, there is no `CHANGELOG.md`, and only `RELEASES.md` changed. The extra field `skill_loaded` is true when the log shows a `Skill` tool call with `name` `release-notes`. Read it separately: a model can pass without loading the skill only by guessing the tokens, which is unlikely, and a model can load the skill and still fail.
- **Harness proof with a stub.** Run `eval --stub --tasks use_skill --trials 2 --stub-variant use_skill=ok,fail`. Trial 1 loads the skill and passes. Trial 2 writes `CHANGELOG.md` and fails.
- **Isolation.** Run `doctor`. Expect `home=<temp>\home; none`, no instruction file outside the workdir and `no managed settings file: none`. The doctor counts `skillPaths` skills as personal. Negative proof without touching `C:\ProgramData` (2026-12-04): run the doctor probe with `managed_settings_path` patched to a temp file whose `skillPaths` names a folder with one skill; the probe then reports the file and the skill.

## Gotchas

- The skill files are written inside `.agent/`, which the temp repo's `.gitignore` ignores, so `git status` does not show them.
- Giga reads skills from `Path.home()` and from `skillPaths`. The harness points `USERPROFILE` and `HOME` at an empty folder. If you run giga by hand without that, your own skills appear in the list. The managed settings file has a fixed path that an empty home cannot hide, so the doctor fails when it exists.
- The `use_skill` stub variant loads the skill with a `Skill` call; measured again on 2026-12-04: trial 1 `pass`, trial 2 `fail` (`RELEASES.md was not created`).
- `instruction_paths` also walks every parent folder of the workdir for `AGENTS.md`, `agent.md` and `.agent/AGENTS.md`. A stray file in the system temp folder or above would be loaded. The doctor checks this.
- `skill_loaded` counts calls by name. It does not prove the model followed the text. The artifact check does.
