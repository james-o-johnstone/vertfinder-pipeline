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
Tests need tippecanoe and Node.js 22 (`.tool-versions`) with `npm ci`.

## Layout
- Package: `src/vertfinder_pipeline/`; CLI subcommands in `cli.py`; shared types in `models.py`
- Workflow: `workflow/Snakefile`, rules in `workflow/rules/*.smk`, config schema `workflow/schemas/`, example `config/config.yaml`
- Stage entry points the rules call: `stages.py` (`python -m vertfinder_pipeline.stages`); RSS/disk stop: `budget.py`
- Rerun keys: `code_hash.py` (per-stage import-closure hash); tool versions: `toolchain.py`; build options: `options.py`
- Shared helpers: `files.py` (JSON, hashing, disk checks), `validation.py` (field checks)
- Test OSM inputs: build them with `tests/osm_fixtures.py`, never real extracts

## Key Conventions
- Rules stay thin: inputs, outputs, params, resources, log and one `stages` call; logic lives in the package
- Stage code reruns are driven by `code_hash`; new runtime data files must be listed in that stage's `data_files` (`CODE` in `workflow/rules/common.smk`)
- Rule or threshold changes: update `docs/processing.md`
- Changes to climb output need before/after evidence: use the `auditing-climb-quality` skill; output goes in `benchmark-data/`
- Never commit generated data (databases, PMTiles, GeoJSON, OSM extracts, elevation tiles)

## Docs
| Topic | Where |
|-------|-------|
| Setup and usage | `README.md` |
| Contributing and evidence | `CONTRIBUTING.md` |
| Climb rules and thresholds | `docs/processing.md` |
| Workflow (config, reruns, outputs) | `docs/workflow.md` |
| OSM inputs | `docs/osm-inputs.md` |
