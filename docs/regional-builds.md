# Regional builds

Build local OSM extracts into verified regional intermediates with the existing
200 m / 5% hill algorithm, native-node core selection and bilinear Viewfinder 1″
(default), or explicit Copernicus GLO-30 (AWS 2021). Builds run
sequentially in separate Python processes and reuse matching, verified results.

## Inputs and tools

Use the existing Python environment with osmium, numpy, rasterio, requests and
tqdm. Install the project's locked npm dependencies with `npm ci`; Node, the
`pmtiles` package and tippecanoe must be available. No API server is needed.

The checkout pins Node.js **22.16.0** in `.tool-versions`. Run from the checkout
with that version for the full build and assembly; a tool-version change during
a run invalidates final acceptance even if its artifacts have finished writing.
With asdf, also export the selection so workers in external output directories
and temporary-directory tests inherit it:

```bash
export ASDF_NODEJS_VERSION=22.16.0
```

Supply downloaded OSM extracts with complete way/node context. The runner never
downloads OSM. Elevation tiles are fetched on demand into a shared, validated
cache. It does not clip extracts to coverage polygons.

## Manifest

For a manifest saved as `regional-inputs/manifest.json`, paths below resolve
relative to `regional-inputs/`, regardless of the shell's working directory:

```json
{
  "version": 1,
  "output_root": "../regional-builds",
  "elevation_cache": "../viewfinder_tiles",
  "elevation_source": "viewfinder",
  "min_free_disk_gib": 30,
  "regions": [
    {
      "id": "bristol",
      "osm_file": "bristol-latest.osm.pbf",
      "provider": "Geofabrik",
      "extract": "europe/united-kingdom/england/bristol",
      "snapshot": "local-download-date"
    }
  ]
}
```

Required root fields: `version`, `output_root`, `elevation_cache`, `regions`.
Version must be integer `1`. Optional `elevation_source` is `viewfinder` (default)
or `copernicus`. Viewfinder requires available 1″ coverage with no silent fallback;
optional `min_free_disk_gib` is a finite nonnegative number, default `30`.
Optional `max_rss_gib` is finite and positive, default `6`. The parent samples the
owned worker process group's aggregate RSS and free disk every second. A budget
breach terminates that group, escalates to SIGKILL after up to five seconds, records
the stop reason/resources and preserves the previous completed pointer. Sampling
is not an OS-enforced hard cap.

Regional workers use an attempt-local SQLite graph spool instead of retaining
the whole region's ways, node-location index and joining arrays in RAM. Extraction
scans ways and nodes separately; joining uses global source-aware topology on
disk. Elevations are sampled in batches of 262,144 nodes with a 2 GiB byte-bounded
LRU cache of decoded terrain tiles, and each joined chain is
split and written individually. Climb rules and IDs match the in-memory reference
processor. Memory includes the current chain, so the report records its maximum
node count as well as aggregate worker RSS.

The spool uses a 32 MiB SQLite page cache, disk-backed temporary sorting and no
SQLite mmap. Graph batches check the free-disk reserve in addition to the parent
monitor. This exchanges more disk I/O and temporary storage for lower memory use.
An interrupted attempt is retained. Normal reruns start new attempts, reusing
fully validated regional outputs. An explicit elevation checkpoint can also
preserve completed extraction/joining and committed finite heights (see below).
After supervisor acceptance and publication of the completed pointer, the runner removes its graph spool and tiling
scratch; final artifacts and reports remain. Failed attempts retain scratch for
diagnosis. Splitting is included in the database-stage timing.
Cleanup failures are recorded separately without invalidating accepted artifacts.

### Continue a preserved elevation-stage graph

An optional region field `resume_from` names a checkpoint JSON outside the output
root. Capture one with `pipeline.regional_resume.capture_checkpoint(ATTEMPT_DIR, OUTPUT_JSON)`
from a stopped elevation-stage attempt with completed extraction/joining. Checkpoints pin the graph, report, worker request, original source
input, graph producer sources, numerical dependency versions and sampling-math
signature. A changed input, incompatible algorithm or mismatched digest is rejected.

The worker clones the preserved graph into its new attempt on APFS; otherwise it
makes an independent copy if the disk reserve permits. It never hardlinks or
updates the preserved graph. The cloned digest and counts are verified before use.
`resume_graph` replaces extraction/joining in the new timings; original stage
times are recorded separately under `resumed_timings_seconds`.

Finite stored heights, including zero, are reused. NULL values are sampled again:
they may be unfinished nodes or previous nodata. Each new elevation batch commits
independently, so an interruption retains completed batches. Reports distinguish
`reused_elevation_nodes` and `sampled_elevation_nodes`, while valid/missing totals
cover the complete graph. Changing cache size or batch size does not authorize a
change to the bilinear calculation or float32 storage.

Sampling compatibility pins the whole elevation implementation plus decoding and
wrapper methods. A legacy checkpoint without those full pins requires an explicit
cache-only transition tied to the original descriptor and exact-height comparison
evidence for the current implementation; it is not silently re-signed. The original
checkpoint and failed attempt remain intact.

The 2 GiB cache bounds retained raster arrays, not all temporary allocations. The
6 GiB process-group stop remains sampled rather than an instantaneous OS hard cap.

Each region requires `id`, `osm_file`, `provider`, `extract`, `snapshot`. IDs are
unique lowercase letters/digits/underscores/hyphens, starting with a letter or
digit. Other labels are nonempty strings. `snapshot` is supplied provenance,
not a verified underlying OSM timestamp. Unknown fields are rejected.

Optional `coverage` names a GeoJSON file containing Polygon/MultiPolygon geometry,
a Feature, or a nonempty FeatureCollection of those geometries. Coordinates must
be finite WGS84 and rings closed. Coverage is recorded as declared/unverified;
omission is recorded as not declared. Neither establishes supported product coverage.

The output root and elevation cache must be disjoint. Keep the manifest, inputs
and coverage files outside the output root. The runner rejects output roots that
contain tracked code, and symlinks within region/attempt paths.

## Run and resume

```bash
env/bin/python scripts/build-regions.py --manifest regional-inputs/manifest.json
```

Rerun the same command to resume. The first failed region stops the batch with a
nonzero exit; verified successful regions remain reusable. Only one runner can
use an output root at a time. Its OS-managed lock is released when the runner and
its worker exit; do not delete the lock file. SIGINT/SIGTERM terminate and reap
the active worker group. An abruptly killed parent may leave its worker finishing;
the inherited lock prevents another run from overlapping it.

Each attempt creates a new directory:

```text
regional-builds/bristol/
  completed.json
  attempts/<attempt-id>/
    worker-input.json
    build.log
    report.json
    climbs.db
    gradients-ways.geojson
    gradients.pmtiles
```

Completed pointers are updated atomically after validation. Previous attempts,
including failures, remain available for inspection. Inspect `build.log` and the
report's `stage`/`error` when a region fails.

Reuse requires matching input/coverage content hashes, normalized configuration,
algorithm code, Python/dependency versions and tile-tool versions/options. Output
hashes and structural checks run again before reuse. Changes or corruption cause
a new attempt; successful artifacts are never overwritten.

A region with zero qualifying hills completes with an empty database and way
FeatureCollection, `tile_status: empty`, and **no PMTiles archive**. Missing tiles
for a nonempty result are a failure.

## Checks and resource records

Completion checks SQLite integrity; climbs/geometry/RTree consistency; finite
geometry and statistics; fixed thresholds; complete matching way GeoJSON; and
readable PMTiles header, metadata, root/leaf directories and tile-data ranges.
This checks archive structure, not every encoded vector-tile payload.

Reports contain source hashes, provenance, counts, stage timings, artifact hashes,
tool versions and peak worker/tool RSS. Missing input elevation samples retain the
existing processor behavior and are counted in the report; emitted artifacts must
still have finite geometry/statistics. Tippecanoe uses one thread and
never uses feature-dropping options. Free disk is checked before each region and
processing stage against the configured reserve. The reserve is a preflight
check, supplemented by sampled runtime monitoring; neither is a hard runtime cap.

These artifacts are inputs for quality review and boundary-aware assembly.
Completion does not certify terrain accuracy, consistent release snapshots,
border deduplication or readiness to deploy.

## Processor-only commands

```bash
env/bin/python -m pipeline --osm-file INPUT --output-dir OUTPUT --database-only --elevation-cache CACHE
env/bin/python -m pipeline --output-dir OUTPUT --tiles
env/bin/python -m pipeline --output-dir OUTPUT --recompute-avg-grad
```

Omit `--database-only` to retain the legacy segment GeoJSON output. Explicit local
OSM input bypasses the UK downloader. Explicit legacy Skadi sampling accepts
`--elevation-source skadi --elevation-raster RASTER`; the regional runner itself
supports Viewfinder 1″ and explicit Copernicus. Source selection is recorded in
reports and persisted dataset provenance.
