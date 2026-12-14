# Trigger evaluation protocol

Measure trigger accuracy objectively before declaring a skill ready.

## Class-balanced test set

Create a JSONL file (outside the repo or in a temporary folder) with equal counts of positive and negative cases:

```json
{"id": "pos-1", "expected": true, "prompt": "..."}
{"id": "neg-1", "expected": false, "prompt": "..."}
```

Good negative cases share vocabulary with the skill but ask for a different workflow (for example, asking to read a migration file when the skill targets writing and applying schema migrations).

## Running evaluations

Option A: Headless CLI via `Bash`:

```bash
penna -p "<prompt>" --mode plan --output-format stream-json --trust
```

Parse the JSONL output for `tool_call` events where `name == "Skill"` and `args.name == "<skill-name>"`.

Option B: Isolated subagents via `Agent`:

Spawn one `Agent(permission_mode="plan", background=false, prompt=...)` per case and check whether the subagent selected the target skill.

## Scoring and tuning

- True Positive (TP): `expected=true` and skill triggered.
- False Negative (FN): `expected=true` and skill did not trigger -> add missing trigger phrasing to `description`.
- False Positive (FP): `expected=false` and skill triggered -> add explicit scope boundary or exclusion to `description`.
- Precision = `TP / (TP + FP)`. Recall = `TP / (TP + FN)`. Aim for >= 0.85 on both before merging.
