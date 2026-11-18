# Launch inputs

Prepare local inputs before using the [regional build runner](regional-builds.md).
Acquisition and extraction do not activate a dataset.

Polygon preparation additionally requires **Shapely 2.2.0** (`env/bin/pip install
shapely==2.2.0`), approved for this offline workflow. The existing rasterio build
does not include GEOS polygon operations.

## Acquire dated sources

```json
{
  "version": 1,
  "output_root": "sources",
  "expected_timestamp": "2026-10-14T20:21:12Z",
  "min_free_disk_gib": 30,
  "sources": [
    {
      "id": "brandenburg",
      "url": "https://download.geofabrik.de/europe/germany/brandenburg-261014.osm.pbf",
      "bytes": 296106962,
      "md5": "bbbb74721a95da4c67afe02ddd34785c"
    }
  ]
}
```

Paths resolve beside the manifest. Source IDs must be unique safe lowercase names.
Use dated HTTPS URLs and pin the provider's byte count and MD5 before acquisition.

```bash
env/bin/python scripts/acquire-launch-inputs.py --manifest acquisition.json
```

Downloads are sequential and have three network attempts. Partial downloads resume
with validated ranges; a server ignoring Range causes a restart. Every final input
must match its pinned length/MD5 and actual PBF replication timestamp. Reports also
record SHA-256. Reuse rechecks bytes and the header, repairing a missing report only
after verification. Differing existing final inputs are preserved and rejected.

The default free-disk reserve is 30 GiB, checked before download and during writes.
The current file's remaining size is included in preflight. An OS lock prevents
concurrent writers to the same acquisition root. Invalid complete partials remain
for inspection; choose a fresh root after correcting an input pin.

## Prepare complete city ways

```bash
env/bin/python scripts/prepare-launch-extract.py \
  --source sources/illinois.osm.pbf --source sources/indiana.osm.pbf \
  --coverage coverage/chicago.geojson --output extracts/chicago.osm.pbf \
  --expected-timestamp 2026-10-14T20:21:12Z
```

Coverage is one nonempty Polygon/MultiPolygon or a Feature containing one. Inputs
must be sorted snapshot PBFs, with complete highway-node references and a common
actual replication timestamp. The optional expected timestamp pins that value.

Selection uses whole highway geometry intersecting coverage plus a configurable
`--context-degrees` buffer (default **0.05 degrees**). It includes boundary contact
and crossings with no mapped vertex inside. Holes and disconnected polygon parts
are retained. Complete selected ways, tags and all their referenced nodes are
written in ID order; relations remain unused, matching the hill processor.

Equal overlapping source objects are included once; different source way copies
or selected shared-node copies fail preparation. Source coordinates are not rounded.
Disk-backed node-location caches avoid a whole-parent Python location index. Only
selected way/reference IDs are retained in Python. Temporary indexes are owned by
the attempt and removed on normal completion/failure. Abrupt process death can leave
an attempt directory for inspection. Memory is measured, not hard-limited.

The report records source/output SHA-256, actual timestamp, coverage/context, counts,
elapsed time and peak process RSS. Verified matching output can be reused; differing
or corrupt output is preserved and requires a fresh path. Promotion of the PBF and
report is per-file, so interruption between them can also require a fresh path.
Reports carry a digest of provenance and measurements (excluding the transient
status field). Reuse checks that digest and compares provenance with current inputs;
it rechecks source headers after hashing and before completion.

This prepares acquisition context. It neither clips serving geometry to product
coverage nor proves complete arbitrarily long climb chains at the product edge.
Use the report and final coverage separately when preparing publication.

## Handle overlaps before hill detection

Merge original highway data across adjacent sources before detecting hills:

```bash
env/bin/python scripts/prepare-launch-extract.py \
  --source sources/united-kingdom.osm.pbf \
  --source sources/ireland-and-northern-ireland.osm.pbf \
  --all-highways --output merged/uk-ireland.osm.pbf \
  --expected-timestamp 2026-10-14T20:21:12Z
```

`--all-highways` is mutually exclusive with `--coverage` and permits only zero
context. It preserves every supplied highway way, including ways later excluded by
running eligibility, and all referenced nodes. It uses reference selection rather
than a whole-parent location cache. Raw merges declare no product coverage. Snapshot,
conflict, missing-reference, alias and verified-reuse checks still apply.

A common OSM timestamp does not make independently processed border hills identical.
The Newry/Carlingford rehearsal produced overlapping Ferryhill Road hills of 1,859.9 m
and 2,811.5 m from the UK and Ireland inputs. The assembler rejected their shared
edges under different hill IDs, retaining the failed attempt without promotion.

Deduplicating original ways first produced a valid 1,568-hill joint result, matching
the Ireland input's complete local graph. Use multi-source preparation for overlapping
city inputs. Broader adjacent regions need a source-ownership/joint-processing choice
before the full batch; independently building all 18 entries is not a release recipe.
