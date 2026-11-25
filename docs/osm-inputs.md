# OSM inputs

`prepare-extract` builds whole-way extracts for a coverage polygon and merged extracts for
neighbouring regions that share roads. The [workflow](workflow.md) runs it for every group
with several sources or a coverage polygon; use it directly to prepare an input by hand.

## Extract complete ways for an area

```bash
uv run vertfinder-pipeline prepare-extract \
  --source sources/illinois.osm.pbf --source sources/indiana.osm.pbf \
  --coverage coverage/chicago.geojson --output extracts/chicago.osm.pbf \
  --expected-timestamp 2026-10-14T20:21:12Z
```

Coverage is one nonempty valid Polygon/MultiPolygon, a Feature containing one, or a
FeatureCollection of such Features, which are unioned. Inputs
must be sorted snapshot PBFs, with complete highway-node references and the same
replication timestamp (or none at all). The optional expected timestamp pins that value,
and the output carries the inputs' timestamp in its header.

Selection uses whole highway geometry intersecting coverage plus a configurable
`--context-degrees` buffer (default **0.05 degrees**). It includes boundary contact
and crossings with no mapped vertex inside. Holes and disconnected polygon parts
are retained. Complete selected ways, tags and all their referenced nodes are
written in ID order; relations remain unused, matching the climb processor.

Equal overlapping source objects are included once; different source way copies
or selected shared-node copies fail preparation. Source coordinates are not rounded.
Disk-backed node-location caches avoid a whole-parent Python location index. Only
selected way/reference IDs are retained in Python. Temporary indexes live in a scratch
directory beside the output and are removed on completion or failure.

The command prints a report with source/output SHA-256, timestamp, coverage/context,
counts, elapsed time and peak process RSS. Each run writes a fresh output, replacing any
existing file at that path once the new extract is complete. Source hashes and headers
are rechecked after extraction, so a source changed mid-run fails instead of producing
a mixed extract.

The context buffer keeps climbs that cross the coverage edge intact, but it is not
clipped back to the coverage afterwards and cannot guarantee arbitrarily long climbs
at the edge are complete.

## Merge overlapping sources before finding climbs

Neighbouring extracts usually overlap at their borders. Merge their highway data
before finding climbs:

```bash
uv run vertfinder-pipeline prepare-extract \
  --source sources/united-kingdom.osm.pbf \
  --source sources/ireland-and-northern-ireland.osm.pbf \
  --all-highways --output merged/uk-ireland.osm.pbf \
  --expected-timestamp 2026-10-14T20:21:12Z
```

`--all-highways` is mutually exclusive with `--coverage` and permits only zero
context. It preserves every supplied highway way, including ways later excluded by
running eligibility, and all referenced nodes. It uses reference selection rather
than a whole-parent location cache. Raw merges declare no coverage. Snapshot,
conflict, missing-reference and alias checks still apply.

Building each overlapping extract separately does not work, even from the same OSM
snapshot. A road crossing the border is chained differently in each input, so the two
builds produce different climbs over the same edges, and the workflow's merge step
rejects them. Put overlapping sources in one [workflow group](workflow.md#groups-and-snapshots),
which merges them for you.
