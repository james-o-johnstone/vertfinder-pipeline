# Agent Instructions

## Package Manager
Use **uv**: `uv sync`, `uv run vertfinder-pipeline COMMAND`. Node deps for PMTiles validation: `npm ci`.

## Commit Attribution
AI commits MUST include:
```
Co-Authored-By: (the agent model's name and attribution byline)
```
Example: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`

## File-Scoped Commands
| Task | Command |
|------|---------|
| Test | `uv run pytest tests/test_module.py -k name` |
| Lint + format | `uv run ruff check --fix path && uv run ruff format path` |
| Typecheck | `uv run mypy path` |

Full checks (same as CI): `uv run pytest`, `uv run ruff check . && uv run ruff format --check .`, `uv run mypy`.
All pre-commit hooks: `uvx pre-commit run --all-files`.

## Layout
- Package: `src/vertfinder_pipeline/`; CLI subcommands in `cli.py`; shared types in `models.py`
- Workflow: `workflow/Snakefile`, rules in `workflow/rules/*.smk`, config schema `workflow/schemas/`, example `config/config.yaml`
- Stage entry points the rules call: `stages.py` (`python -m vertfinder_pipeline.stages`); RSS/disk stop: `budget.py`
- Rerun keys: `code_hash.py` (per-stage import-closure hash); tool versions: `toolchain.py`; build options: `options.py`
- Shared helpers: `files.py` (JSON, hashing, disk checks), `validation.py` (field checks)

## Key Conventions
- New runtime data files a stage reads must be listed in that stage's `data_files` (`CODE` in `workflow/rules/common.smk`), or `code_hash` won't rerun it when they change
- `workflow/` and `tests/` have their own `AGENTS.md` with conventions for those directories
- Rule or threshold changes: update `docs/processing.md`
- Changes to climb output need before/after evidence: use the `auditing-climb-quality` skill; output goes in `benchmark-data/`
- Never commit generated data (databases, PMTiles, GeoJSON, OSM extracts, elevation tiles)
- Before pushing or opening a PR, use the `pre-push-review` skill
- Skills live in `.agents/skills/`; `.claude/skills/` holds symlinks to them, so add new skills the same way

## Docs
| Topic | Where |
|-------|-------|
| Setup and usage | `README.md` |
| Contributing and evidence | `CONTRIBUTING.md` |
| Climb rules and thresholds | `docs/processing.md` |
| Workflow (config, reruns, outputs) | `docs/workflow.md` |
| OSM inputs | `docs/osm-inputs.md` |
