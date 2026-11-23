# Processing groups

Neighbouring regions that share roads must be processed together, or the same border
road becomes different climbs in each build. Processing groups partition a
[regional input manifest](regional-builds.md) into graph-disjoint groups, merge each
multi-region group into one input, and prove that no running-eligible way or node is
shared between groups.

```json
{
  "version": 1,
  "regions_manifest": "regions.json",
  "expected_timestamp": "2026-10-14T20:21:12Z",
  "output_root": "prepared",
  "build_output_root": "builds",
  "output_manifest": "compiled-regions.json",
  "min_free_disk_gib": 30,
  "max_rss_gib": 6,
  "groups": [
    {"id": "uk-ireland", "members": ["united-kingdom", "ireland-and-northern-ireland"]}
  ]
}
```

Every region in the referenced manifest must appear exactly once across the groups;
a region with no neighbours is a group of one. Unknown fields,
invalid IDs, duplicate/missing members, aliases and overlapping protected roots fail
before preparation. Paths resolve beside the group manifest.

```bash
env/bin/python scripts/prepare-processing-groups.py --manifest groups.json
env/bin/python scripts/build-regions.py --manifest compiled-regions.json
```

Multi-input groups use raw `--all-highways` merging, preserving original references
and tags and rejecting differing copies. Single-input groups recheck actual headers
and hashes and reference the existing PBF. No source location index is needed for
raw merging. The common actual OSM timestamp is checked independently of labels.

Prepared attempts live under `output_root/groups/ID/attempts/UUID/`. A completed
pointer selects output accepted by the whole ownership-checked batch. Newly verified
merges first get a separate candidate pointer; an ownership failure retains those
candidates for restart without replacing prior completed pointers. Reruns revalidate producer fingerprints, sidecar
digests, snapshots and output hashes before reuse; corrupt or changed outputs create
a fresh attempt. Source files and previous completed artifacts are preserved.

Before publishing the compiled manifest, a monitored worker audits running-eligible
original way IDs and referenced node IDs across groups in SQLite. Different ways
sharing a junction node can still affect climb continuity, so either kind of shared
ownership blocks publication and reports the groups/ID to regroup. Shared references
inside one joint group are allowed. Stair, access and SAC exclusions mirror the
processor. This proves separation within the acquired eligible graph, not worldwide
coverage or terrain accuracy.

The compiled manifest preserves the source manifest's `elevation_source` and
`elevation_cache`, including the resolved Viewfinder default. To use different
sources for independent groups, build separate source-specific regional manifests
and assemble their verified reports together; keep connected groups intact.

Ownership attempts live under `output_root/ownership-audit/attempts/UUID/`. Reports
and the staging database are hash-checked before reuse. Raw source reuse does not
depend on orchestration-only edits when the source producer recipe is unchanged.

Workers run sequentially with inherited locks. The shared resource monitor samples
aggregate owned-process-group RSS and free disk every second. Defaults are 6 GiB
RSS and 30 GiB free disk. Budget breaches stop the owned group, record observations
in `supervisor.json`, and preserve prior compiled manifests. These are monitored
stops, not OS hard caps. Interrupted unique scratch remains inspectable.

The compiled manifest and its `.report.json` companion are replaced per-file after
all checks pass. The report preserves all member declarations. Multi-input build
groups omit coverage rather than attaching an incomplete member polygon;
single-region groups keep their coverage.
Parsed manifest/coverage bytes are bound to the input snapshot, and producer recipes
are rechecked before completion, including reused merges.
