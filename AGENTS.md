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
Tests need a git checkout, tippecanoe and Node.js 22 (`.tool-versions`).

## Layout
- Package: `src/vertfinder_pipeline/`; CLI subcommands in `cli.py`; shared types in `models.py`
- Regional builds: `regional_build.py`, `regional_resume.py`, `regional_assembly.py`, `processing_groups.py`
- Build attempts (supervision, reports, reuse pointers): `attempts.py`; checkout and tool versions: `toolchain.py`
- Shared helpers: `files.py` (JSON, hashing, locks, disk checks), `validation.py` (manifest fields)
- Test OSM inputs: build them with `tests/osm_fixtures.py`, never real extracts

## Key Conventions
- Workers relaunch via `regional_build.cli_command(...)`; never call script paths
- Build reports hash every package file (`regional_build.SOURCE_FILES`); keep runtime files inside the package
- Rule or threshold changes: update `docs/processing.md`
- Changes to climb output need before/after evidence: use the `auditing-climb-quality` skill; output goes in `benchmark-data/`
- Never commit generated data (databases, PMTiles, GeoJSON, OSM extracts, elevation tiles)

## Docs
| Topic | Where |
|-------|-------|
| Setup and usage | `README.md` |
| Contributing and evidence | `CONTRIBUTING.md` |
| Climb rules and thresholds | `docs/processing.md` |
| OSM inputs | `docs/osm-inputs.md` |
| Processing groups | `docs/processing-groups.md` |
| Regional builds and assembly | `docs/regional-builds.md`, `docs/regional-assembly.md` |
