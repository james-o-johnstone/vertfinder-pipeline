# Regional assembly

Assemble completed [regional builds](regional-builds.md) into one `climbs.db`,
one way GeoJSON and one `gradients.pmtiles`. Hill thresholds remain 200 m / 5%;
geometry/statistics are copied without resampling and existing hill IDs are retained.

## Manifest and command

```json
{
  "version": 1,
  "output_root": "combined-builds",
  "min_free_disk_gib": 30,
  "regions": [
    {"id": "bristol", "report": "region-builds/bristol/attempts/ATTEMPT/report.json"},
    {"id": "berlin", "report": "region-builds/berlin/attempts/ATTEMPT/report.json"}
  ]
}
```

Paths resolve beside the manifest. Required root fields are `version`, `output_root`
and a nonempty `regions` list; optional disk reserve defaults to 30 GiB. Region entries
contain only a unique safe `id` and a `report` path. Unknown fields are rejected.
Keep output and source-attempt directories disjoint.
Optional `max_rss_gib` defaults to 6; the shared worker monitor samples aggregate
owned-process-group RSS and free disk every second and stops budget-breaching attempts
without replacing a completed pointer. These are monitored stops, not kernel hard caps.

```bash
env/bin/python scripts/assemble-regions.py --manifest assembly.json
```

Input reports must be completed supported-runner builds with matching region IDs,
effective options and current pipeline signatures. The signature records hill
processor/joiner/elevation code, the disk-backed backend and relevant Python dependency versions. Older reports
without signatures must be rebuilt through the supported runner. Input artifact
hashes and structural checks run before assembly, after processing and before reuse.

## Deduplication and overlap checks

- Same ID and identical metadata/semantic geometry: include once, recording contributing regions.
- Same ID with different content: fail with the conflicting ID/region.
- Exact coordinate edges shared by differently identified hills in different regions:
  fail with the involved IDs/regions. Edge direction does not affect this check.
- Within-region overlaps retain existing processing semantics.

A disk-backed staging index tracks every region's ownership, including duplicate
copies. Input order does not change combined rows or generated way GeoJSON. PMTiles
compression bytes are not guaranteed identical across independent builds.

This is not full cross-border reconciliation. Coordinate edits, differently
subdivided edges and below-threshold source portions are not completely detectable
from the existing hill databases. Conflicts need input/reconciliation work; the
assembler does not silently rename IDs, choose a conflicting copy or invent joins.

## Attempts and validation

Each run uses `OUTPUT/combined/attempts/ID/`; `combined/completed.json` points to a
validated attempt. Rerun the command to reuse matching verified output. Changed code,
inputs, configuration/tools or corrupt outputs create a fresh attempt. Prior attempts
remain intact. Only one runner can hold an output-root lock; interruption terminates
the active worker/tool group.

Reports record source report hashes/fingerprints, counts, duplicate contributors,
timings, versions, artifact hashes and peak resources. SQLite/geometry/RTree checks,
complete matching way features and PMTiles directory/index checks run before completion.
An empty result has empty DB/GeoJSON, `tile_status: empty` and no PMTiles archive.
Tippecanoe uses one thread and no feature-dropping options. After supervisor
acceptance and completed-pointer publication, assembly removes its staging database and tiling scratch. Failed
attempts retain them for diagnosis; completed artifacts and source datasets remain.

Assembly outputs are local intermediates. Supplied snapshots/coverage are not thereby
verified. Automated elevation-quality handling is deferred in favour of the existing
bad-climb reporting feature. Deployment and international discovery remain separate.
