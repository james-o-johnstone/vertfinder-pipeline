---
name: auditing-climb-quality
description: Use when assessing Vertfinder climb quality across pipeline revisions, especially flat-edge trimming, steep-core selection, unexpected splits or fragmentation, missing climbs, changed boundaries, or suspicious elevation profiles and gradients.
---

# Auditing Climb Quality

Compare the same physical ascent before and after processing. More climbs and higher gradients are descriptive changes, not quality verdicts. An unchanged ID may identify only the best child.

Read [the audit method](references/audit-method.md) for metrics, controls and historical regressions.

## Establish the comparison

1. Identify baseline/candidate checkouts, commits **and uncommitted diffs**, artifact paths, OSM hashes, DEM release/sampling, thresholds and processing order. Separate core-selection criteria from stored-summary eligibility. Record the intended treatment of interior plateaus.
2. Use identical cached inputs and bounded samples; start with existing artifacts. Discover tools and their `--help`; historical scripts may have been removed. Save evidence under an ignored `benchmark-data/<audit>/` directory.
3. Separate checks: **structural consistency**, **segmentation/product quality**, **independent elevation accuracy**, and **API/map/profile agreement**. Passing one does not establish the others.

## Match parents to every outcome

Prefer original way/node identity and ordered source ranges. Otherwise use measured geometry overlap with a stated tolerance. Match many-to-many, including removed parents and children below minimums; names and ID suffixes are hints.

Inspect export semantics. Discarded `_t*` geometry may remain as `climb=False`; count published climbs separately from diagnostic fragments. For each changed parent, account for endpoint cuts and interior gaps, retained/removed distance and gain, child eligibility, overlaps, and source-range continuity.

Classify each split: genuine reversal, interior plateau/core-selection policy, DEM/structure artifact, slicing/bucket effect, or unresolved. **No descent alone does not prove an intentional steep-core split is wrong.** Edge trimming and interior splitting are separate decisions.

## Judge the actual profiles

Overlay baseline, candidate children, discarded portions and valid independent terrain at identical positions on the **original parent**, not just retained cores. Exercise production rounding, bucketed statistics and stage order; endpoint rise/run alone may not reproduce eligibility. Run the boundary and shape controls in the reference.

Sample changed, unchanged, split, disappeared and near-threshold parents reproducibly. Keep named problem cases separate from a random/stratified sample. Without independent terrain, judge relative segmentation; leave physical accuracy unverified.

## Required evidence

| Output | Required contents |
|---|---|
| Case ledger | Parent → all children/remnants; source ranges; endpoint cuts versus interior gaps; kept/lost metres and gain; grade/eligibility deltas; split/rejection reason; confidence |
| Profiles | Shared-distance CSVs/plots; raw parent context; reference coverage and processing |
| Summary | Parent-level survival, splits, missing coverage, threshold crossings, outliers; sampling denominators and exclusions |
| Verdict | Improvement, regression, mixed or inconclusive; concrete examples; unresolved policy/source questions; artifact and local deep-link references |

Keep production data, servers and thresholds intact. Present recommendations separately from implementation.

## Common mistakes

- Steeper child averages can hide lost ascent and survivor bias.
- Geometry left in GeoJSON is not necessarily a selectable climb.
- A valid TIFF or matching ground DTM is not proof of real terrain coverage or bridge-deck accuracy.
- Historic Skadi fragmentation is not evidence of current Copernicus fragmentation.
