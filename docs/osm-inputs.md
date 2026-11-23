# OSM inputs

These tools prepare reproducible OSM inputs for the [regional build runner](regional-builds.md):
dated downloads pinned by size and checksum, whole-way extracts for a coverage polygon,
and merged extracts for neighbouring regions that share roads.

## Download dated sources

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
env/bin/python scripts/acquire-osm-sources.py --manifest acquisition.json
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

## Extract complete ways for an area

```bash
env/bin/python scripts/prepare-osm-extract.py \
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
written in ID order; relations remain unused, matching the climb processor.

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

The context buffer keeps climbs that cross the coverage edge intact, but it is not
clipped back to the coverage afterwards and cannot guarantee arbitrarily long climbs
at the edge are complete.

## Merge overlapping sources before finding climbs

Neighbouring extracts usually overlap at their borders. Merge their highway data
before finding climbs:

```bash
env/bin/python scripts/prepare-osm-extract.py \
  --source sources/united-kingdom.osm.pbf \
  --source sources/ireland-and-northern-ireland.osm.pbf \
  --all-highways --output merged/uk-ireland.osm.pbf \
  --expected-timestamp 2026-10-14T20:21:12Z
```

`--all-highways` is mutually exclusive with `--coverage` and permits only zero
context. It preserves every supplied highway way, including ways later excluded by
running eligibility, and all referenced nodes. It uses reference selection rather
than a whole-parent location cache. Raw merges declare no coverage. Snapshot,
conflict, missing-reference, alias and verified-reuse checks still apply.

Building each overlapping extract separately does not work, even from the same OSM
snapshot. A road crossing the border is chained differently in each input, so the two
builds produce different climbs over the same edges, and
[assembly](regional-assembly.md) rejects them. Merge overlapping inputs first, or use
[processing groups](processing-groups.md) to do this for a whole set of regions.
