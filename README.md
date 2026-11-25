# Vertfinder pipeline

The data pipeline behind [Vertfinder](https://www.vertfinder.run). It finds running
climbs in OpenStreetMap road and path data and measures them against a digital
elevation model. The output is a SQLite climb database and gradient map tiles.

This repository is the published method by which Vertfinder's climb data is derived
from OpenStreetMap, as provided for in section 4.6 of the Open Database License.

## How climbs are found

1. OSM ways that can be run on are kept. Private or no-access ways, explicit SAC T3–T6
   mountain paths and other unsuitable ways are dropped. Separately mapped pavements
   (`footway=sidewalk`) become roads with a pavement and never join trails. Accessible
   outdoor steps join as trails.
2. Ways are chained through shared nodes into continuous routes. Source sections are
   preserved, and chaining stops at ambiguous forks.
3. Each route is sampled against the elevation model at its native OSM nodes.
4. A steep core is selected and flat edges are trimmed. A climb must be at least
   200 m long with an average gradient of at least 5%. Steps-only staircases with
   at least 20 m of gain may be shorter.
5. Each climb gets a grade-adjusted (flat-equivalent) distance from the GAP model in
   `src/vertfinder_pipeline/gap_model.json`.
6. Optionally, `vertfinder-pipeline places` names each climb's nearest settlement,
   enclosing named park or wood, and walking or cycling route.

[docs/processing.md](docs/processing.md) has the full rules and thresholds.

## Setup

Runs on Linux and macOS; the regional builds rely on POSIX file locks and process groups.
Requires [uv](https://docs.astral.sh/uv/), which installs Python 3.13 and the locked
dependencies, plus [tippecanoe](https://github.com/felt/tippecanoe) for map tiles.
Regional builds also need Node.js 22 to validate PMTiles; `.tool-versions` pins it for
[asdf](https://asdf-vm.com/) users.

```bash
uv sync
npm ci
```

## Usage

Download an extract, for example from [Geofabrik](https://download.geofabrik.de/), then:

```bash
uv run vertfinder-pipeline process --osm-file bristol-latest.osm.pbf --output-dir build
uv run vertfinder-pipeline places --db build/climbs.db --osm-file bristol-latest.osm.pbf
uv run vertfinder-pipeline tiles --output-dir build
tippecanoe -o build/gradients.pmtiles -Z10 -z16 --layer=gradients build/gradients-ways.geojson
```

Elevation tiles are downloaded on demand into `viewfinder_tiles/`. The default source
is Viewfinder Panoramas 1″; use `--elevation-source copernicus` for Copernicus DEM
GLO-30. Missing coverage fails rather than falling back silently. Run
`uv run vertfinder-pipeline --help` for every command, and `COMMAND --help` for its options.
Add `--debug` before the command to print a full traceback when a command fails.

For countries or several regions, use the disk-backed [regional builds](docs/regional-builds.md)
and [assembly](docs/regional-assembly.md). They fingerprint the package files and refuse to
write over the source tree, so run them (and `prepare-groups`) from a git checkout:

```bash
uv run vertfinder-pipeline build-regions --manifest MANIFEST
uv run vertfinder-pipeline assemble-regions --manifest MANIFEST
```

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Run the tests inside a git checkout with tippecanoe and Node.js installed. CI runs all
three checks on every pull request. To run them before each commit, install the hooks:

```bash
uvx pre-commit install
```

## Guides

| Guide | Contents |
|---|---|
| [Processing and eligibility](docs/processing.md) | Elevation sources, climb shape, joining and trail rules, outputs |
| [OSM inputs](docs/osm-inputs.md) | Pinned downloads, whole-way extracts and merging overlapping sources |
| [Processing groups](docs/processing-groups.md) | Graph-disjoint grouping and ownership validation |
| [Regional builds](docs/regional-builds.md) | Disk-backed builds, resource limits, validation, reuse and checkpoints |
| [Regional assembly](docs/regional-assembly.md) | Combining validated regional databases and tiles |

## Licences

The code is licensed under the [Apache License 2.0](LICENSE).

Data you build with it carries the licences of its inputs:

- OpenStreetMap data is © OpenStreetMap contributors under the
  [Open Database License](https://www.openstreetmap.org/copyright). Climb databases and
  tiles derived from it are derivative databases under that licence.
- Elevation data keeps its own terms. See
  [Viewfinder Panoramas](https://viewfinderpanoramas.org/) and
  [Copernicus DEM](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM),
  and credit them wherever you publish results.
