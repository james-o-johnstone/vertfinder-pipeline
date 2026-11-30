# Climb-quality audit method

## 1. Freeze and scope the experiment

Record both revisions, dirty diffs, source/input hashes, effective configuration,
build reports, database schema and matching tile archives. Inspect the actual
pipeline, tests and eligibility functions in the selected checkout. Confirm which
checkout or worktree holds the candidate change.

Compare a pre-change baseline against the candidate on the **same OSM geometry,
DEM tiles, interpolation and processing settings**. If other changes are present,
isolate trimming with a supported toggle or a bounded replay; otherwise label the
comparison confounded. Reuse cached source data before downloading or rebuilding.
Full-country builds are not the first quality experiment.

Discover supported commands in that revision. Typical places to inspect are
`process.py`, `way_chaining.py`, `climb_cores.py`, `elevation_sources.py`,
`disk_pipeline.py`, `stages.py` (`regional_build.py` before the Snakemake workflow) and `regional_artifacts.py` under
`src/vertfinder_pipeline/`, plus `tests/`; older revisions keep them in `pipeline/`.
Check `vertfinder-pipeline COMMAND --help` and output-path behavior before running.
Run commands through `uv run` so each checkout uses its own locked environment.
Do not run a default rebuild that deletes a database or replace the active tiles.

Record separately:

- Highway/access/SAC/steps eligibility and source-aware joining policy.
- DEM release, cached tiles, sampling/interpolation, resampling spacing and any
  smoothing. Raw elevations, processed elevations and display smoothing differ.
- Reversal prominence, core score/minimum grade, window size and tie-breaking.
- Minimum published length/gradient, segment rounding, gradient buckets and summary
  rounding. A core's endpoint rise/run test may differ from its stored statistic.
- Order of joining, reversal splitting, core selection, filtering and publication.
- Which child keeps the parent ID, how extra children are named, and how discarded
  pieces appear in intermediate GeoJSON, database, tiles and API results.

The current minimums are **200 m / 5%**, with **5 m** reversal prominence (see
`docs/processing.md`). Verify the compared branches' actual values; do not silently
change them to make a candidate pass.

## 2. Structural and whole-output checks

Open supplied databases read-only. Check integrity, unique climb identities,
climb/geometry/RTree coverage, valid finite coordinates/statistics and published
minimums through the applicable production validators. Recompute summaries from
stored segment geometry with the actual production statistic and rounding.
Compare core-selection eligibility against final storage eligibility explicitly.

Keep denominators distinct: source ways, joined parents, direction parts, core
fragments, diagnostic leftovers, published DB climbs and tile features. A change
in one is not a change in another. RTree/search timing measures performance,
not physical climb quality.

## 3. Reconcile physical coverage and lineage

Start with original source identity and ordered node/edge intervals. A parent
may map to several children, and joining changes can create many-to-many mappings.
An ID can survive while losing most of its original geometry. Coordinate/name
lookups must also check location and route identity.

If source ranges are unavailable, match polylines spatially and measure retained
length on the parent. State the coordinate precision, projection/distance method,
tolerance and overlap rule. Exact rounded edges are a useful fast pass but can
miss partial endpoint edges or resampled vertices. Avoid treating nearby parallel
roads, switchbacks, bridges or coincident paths as interchangeable.

For every sampled parent, account for:

- Every published child and every discarded or below-threshold portion.
- Start/end cuts separately from interior removals, with their lengths and grades.
- Retained and lost length **and positive gain**, plus their fractions of the
  original parent; preserve a union so overlapping children are not double-counted.
- Parent-to-child distance/grade/gain deltas and final eligibility margins.
- Source-range ordering, continuity, duplicate coverage and artificial connectors.
- First stage changing eligibility or identity, and the exact rejection reason.

### Worked example

A 700 m parent becomes a 290 m best core retaining ID `P`, a 280 m `P_c1`, and a
130 m interior `P_t0` marked `climb=False`. This is **two published children**, not
three climbs or an unchanged `P`. Retained length is 570/700 = 81.4%; the 18.6%
removed is an **interior connector**, not an endpoint shoulder. Determine removed
gain from the actual profile. Test each child's final 200 m/5% eligibility.

If the connector is a gentle ascent without a 5 m reversal, describe the change
as interior core selection. It may fit a steep-core product or undesirably split
a continuous ascent. Adjudicate against the intended product behavior, rather
than declaring improvement from steeper averages or a bug solely from no descent.

## 4. Profile and threshold controls

Retain full parent context when plotting or measuring error. Sample the baseline,
candidate and reference at identical cumulative-distance positions. Report any
resampling separately from the branch's native production output. Normalizing
both trimmed outputs to 0–100% length does not establish geometric alignment.

Minimum control set, using the production pipeline's rounding/stage order:

| Control | Inspect |
|---|---|
| Flat shoulder → sustained ascent → flat shoulder | Endpoint cuts, retained core/gain and expected core identity |
| Continuous ascent with an interior plateau or gentle rise | Distinguish intentional core separation from accidental fragmentation |
| Genuine summit/descent and valley/ascent beyond configured prominence | Preserve justified reversals and source portions |
| 199 m at 10%; 200 m at 4.9%, 5% and 8% | Exact inclusion/exclusion and rounding boundaries |
| 200 m at 5% up, then 200 m at 5% down | Both real threshold legs have 10 m rise; detect lost qualifying legs |
| Flat 200 m with an erroneous 10 m endpoint | A false climb is possible; preserving endpoints is not a cure |
| Uneven node spacing, tiny terminal slice, reversed input and missing heights | Window/node-boundary artifacts, traversal and documented nodata behavior |

For splitting, locate the actual valley/drop, internal low-score interval or
window boundary that caused it. Inspect recursive core selection, ties and the
last short bucket when relevant. A 195 m child failing a 200 m minimum is an
expected eligibility effect, but the loss of its ascent still belongs in the
parent-level product assessment.

Changing summary statistics must not substitute for checking whether a runner
still receives a coherent useful ascent. Do not add smoothing, clipping, gradient
boosting or threshold changes merely to obtain a passing audit.

## 5. Independent terrain evidence

Use numeric independent terrain data on the same mapped geometry where available.
Record provider, release/acquisition date, horizontal CRS/transform, vertical
datum, sampling, nodata and valid along-route coverage. A finite all-zero raster
on a known upland route is not a valid reference. Exclude unusable cases from
accuracy statistics and report attempted/usable/excluded denominators.

Useful references from previous audits include EA LiDAR DTM in England, Scottish
Remote Sensing Portal LiDAR DTM, and SwissALTI3D 2 m terrain. Fetch metadata and
verify current services before reuse. Official trail pages corroborate route
identity and context; published whole-route distance/gain is not automatically
comparable to one mapped source way or qualifying climb.

Compute per-parent/case, then summarize with explicit weighting:

- Shape MAE/RMSE after a stated constant vertical-offset adjustment.
- Endpoint elevation-difference error, positive gain and real peak/valley retention.
- Signed gradient error over matched distance windows; 100 m was used previously.
- Eligibility/boundary disagreements and false/missed climb candidates.

Keep the raw independent profile visible. Filtering both reference and candidate
identically can conceal real crests or endpoint problems. An offset correction
does not validate absolute heights or harmonize datums for mixed-source data.
Use dtype-aware tolerances; fixed decimal tolerances can be tighter than a
float32 ULP at mountain elevations.

A ground DTM cannot validate bridge-deck elevations. Inspect bridge/tunnel/layer
and access/difficulty tags **per contributing portion**, not only the first way.
Cliffs, buildings and canopy can affect a surface DEM; flag competing hypotheses
without claiming an unmeasured cause. Do not apply an arbitrary global slope cap
that removes genuinely steep trails.

## 6. Sampling and conclusions

Review a reproducible stratified sample of trimmed-only, split, disappeared and
unchanged parents, roads/trails/steps, and threshold margins. Oversample severe
coverage/gain losses and grade outliers for diagnosis. Keep named sentinels and
random/stratified estimates separate; report sampling weights if estimating a
population rate. Include vanished and nonqualifying children to avoid survivor
bias. Report parent-weighted and length/gain-weighted effects where informative.

For representative cases, verify the candidate database, tiles and any app serving them: selected ID,
map geometry, profile endpoints, reported distance/grade, child selection and
whether remnants are actually selectable. Use isolated servers or explicit
artifact routing. An HTTP 200 or clean DB does not validate climb semantics.

Produce a case ledger, shared-distance profile CSVs/plots, cohort summary and
verdict. Each case needs classification, numeric evidence, confidence and source
links/coordinates. Label relative segmentation findings separately from terrain
accuracy. An audit can establish a useful boundary improvement while physical
elevation accuracy remains unverified. Mixed or inconclusive is a valid outcome;
report the next targeted check rather than fabricate one universal pass.

## Historical regression catalogue

These are **sentinels to recheck**, not current failures or a representative sample.
Resolve current geometry/location before using historic OSM IDs.

| Case | Lesson to retain |
|---|---|
| Mount Sanitas / Sanitas Valley, Boulder | Earlier SRTM (Skadi) profiles fragmented; later Copernicus profiles were already continuous. An old source-specific smoothing win does not transfer automatically. |
| Grouse Grind, Vancouver | A namesake elsewhere caused a false match. Selected steps way 236153221 was only one component, not the whole trail; steps eligibility changed after the early audit. |
| Uetlibergweg / Uetlibergstrasse | Distinguish the sustained ascent from a short source-way control and from a merged climb sharing a base ID. |
| Alte Stechelbergstrasse, Switzerland; historic way 316669298 | SRTM (Skadi) produced extreme false gradients; Copernicus reduced the spike but Swiss terrain still contradicted a qualifying road climb. Smoother is not necessarily correct. |
| Troopers Hill-area / Leigh Woods / selected Box Hill geometry | Independent terrain contradicted some qualifying DEM-derived profiles. Preserve exact geometry and unresolved source/structure context. |
| Park Street, Constitution Hill, Marlborough Hill, steeper Bristol footway | Useful urban continuity controls; nearby roads and duplicate names need location checks. |
| Archfield Road | A positive local continuity case for filtering is not justification for global smoothing. |
| Dalby Forest, Arthur's Seat, Conic Hill, Pen y Fan reference attempts | Missing coverage or all-zero upland references must remain excluded, not counted as accuracy successes. |

Reference starting points: [Copernicus](https://registry.opendata.aws/copernicus-dem/),
[EA data services](https://environment.data.gov.uk/),
[Scottish LiDAR](https://remotesensingdata.gov.scot/),
[SwissALTI3D](https://www.swisstopo.admin.ch/en/height-model-swissalti3d),
[Mount Sanitas](https://bouldercolorado.gov/trail/mount-sanitas),
[Grouse Grind](https://www.grousemountain.com/grousegrind).
