---
name: pre-push-review
description: Use before pushing commits or opening a pull request in this repo, to review the branch diff against main with a fresh reviewer and check it against the repo's conventions.
---

# Pre-push Review

Review the branch before it leaves the machine, while problems are cheap to fix.

## 1. Checks

Run the same checks as CI and stop on any failure:

```bash
uv run pytest
uvx pre-commit run --all-files
```

## 2. Independent review

The reviewer must not be the agent that wrote the diff. Dispatch a fresh subagent (or use the
harness's code-review command) with only this brief, not your own summary of the change:

> Review `git diff $(git merge-base origin/main HEAD)` in this repo for correctness bugs, regressions
> in climb output and broken rules from `AGENTS.md` (and any `AGENTS.md` in a directory the diff
> touches). Report each finding with file, line and a concrete failure scenario. Do not edit files.

Fix every finding that holds up, or record why it doesn't.

## 3. Repo rules

Confirm each of these against the diff; each one is a box in the pull request template:

- Rule or threshold changes are reflected in `docs/processing.md`.
- Climb output changes have before/after evidence from the `auditing-climb-quality` skill, kept in
  `benchmark-data/` and summarised in the pull request.
- New runtime data files are listed in the stage's `data_files` (`CODE` in `workflow/rules/common.smk`).
- No generated data is staged (databases, PMTiles, GeoJSON outside `config/coverage/`, OSM extracts, elevation tiles).

## 4. Push

Push only when steps 1–3 are clean. Fill in the pull request template's checklist truthfully.
