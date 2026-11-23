# Contributing

Thanks for helping improve how Vertfinder finds climbs. This repository is the source
of the climb data on [Vertfinder](https://www.vertfinder.run), so changes here change
which climbs runners see and how they are measured.

## Reporting a bad climb

If a climb on the map looks wrong (split in the wrong place, missing, too steep, on a
private road), use the report button on that climb in Vertfinder. The report keeps a
snapshot of the climb and its geometry, which is more useful than a description.

Open an issue here for problems with the method itself, such as a class of paths that
should or should not count, or an elevation source issue. Include OSM way IDs or
coordinates for at least one example.

Wrong road or path data, such as missing access tags, belongs in
[OpenStreetMap](https://www.openstreetmap.org/fixthemap) itself. Fixes there reach
Vertfinder on the next rebuild.

## Setup

See [Setup in the README](README.md#setup). Run the checks from a git checkout with
tippecanoe and Node.js installed; CI runs the same three on every pull request:

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

`uvx pre-commit install` runs them before each commit.

## Making changes

- Open an issue before large changes to chaining, trimming or eligibility, so we can
  agree on the policy before the code.
- Add or update tests in `tests/` for every behaviour change. `tests/osm_fixtures.py`
  builds small OSM inputs, so tests don't need real extracts.
- Keep [docs/processing.md](docs/processing.md) in step with any change to rules or
  thresholds. It is the published description of the method.
- Don't commit generated data: databases, PMTiles, GeoJSON, OSM extracts or elevation
  tiles.
- Keep code self-documenting and fully typed; mypy runs in strict mode. Add comments
  only where the logic is not obvious.

## Showing a change improves climbs

A change that alters climb output needs evidence. More climbs or steeper averages are
not improvements on their own.

Compare the same area before and after the change using identical OSM and elevation
inputs, and show:

- what happened to each affected climb (kept, trimmed, split, removed or new)
- elevation profiles for representative cases, including at least one that got worse
  if any did
- the sample size and how cases were chosen

The [climb-quality audit skill](.claude/skills/auditing-climb-quality/SKILL.md) and its
[method](.claude/skills/auditing-climb-quality/references/audit-method.md) describe the
full process. Coding agents such as Claude Code pick it up automatically from this repo.
Keep audit output in `benchmark-data/`, which is ignored, and attach a summary to the
pull request.

## Licence

By contributing, you agree that your contributions are licensed under the
[Apache License 2.0](LICENSE). Datasets built from OpenStreetMap with this code are
licensed under the [Open Database License](https://www.openstreetmap.org/copyright).
