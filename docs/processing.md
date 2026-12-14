# Processing and eligibility

## Elevation

Viewfinder Panoramas' **1 arcsecond** collection is the default. Builds fetch only
the required 3601 × 3601 HGT entries from regional ZIPs using HTTP Range, caching
them in `viewfinder_tiles/`. Missing 1″ coverage fails explicitly; there is no
silent 3″ or alternative-source fallback. The collection is not globally complete.

`--elevation-source copernicus` uses Copernicus GLO-30 (AWS 2021 release) with a
`copernicus_tiles/` cache. `--elevation-cache PATH` selects another cache. Sampling is
bilinear and uses each tile's real transform, including latitude-dependent longitude
resolution. Pixel nodata remains NaN; missing point coverage fails explicitly. At a
covered outer boundary where neighbouring data cannot complete the bilinear kernel,
a nearest-pixel fallback is logged.

```bash
uv run vertfinder-pipeline process --osm-file INPUT --output-dir OUTPUT
# Optional prefetch (tiles are otherwise fetched on demand):
uv run vertfinder-pipeline download-elevation --bbox -2.7 51.4 -2.5 51.5
# Copernicus for regions outside Viewfinder 1″ coverage:
uv run vertfinder-pipeline process --osm-file INPUT --output-dir OUTPUT --elevation-source copernicus
```

The selected source and valid-sample coverage are printed during processing.
The processor uses the same on-disk road graph stages as the workflow, with scratch files in
a temporary directory inside `OUTPUT`. It builds a new `OUTPUT/climbs.db` beside the old one
and replaces it only on success. Use the [workflow](workflow.md) for large areas: it runs
resource-monitored builds per group and combines them.

## Climb shape

Each joined route is split where its direction reverses by at least **5 m** of
elevation. Each part then has its steep cores selected on its original OSM nodes,
scoring ascent above 3% consistently uphill. Candidates must meet the 200 m / 5%
minimums using the stored segments and the 100 m bucketed average gradient. The best
core keeps the parent ID; further eligible runs become separate climbs with a `_c`
suffix. Flat leftovers are not published.

Each database stores `dataset_metadata` provenance: elevation source IDs, the
`native-node-v1` core model and whether the sources were complete. Assembly combines
these. Databases without provenance read as unknown. Regional graph batches pin
sampled tile hashes with stored heights, rejecting changed tiles or a source switch
on continuation.

## Climb joining and trail eligibility

A climb needs at least **200 m** and a **5% average gradient**. Connected
eligible ways can form one climb across name, surface or allowed hiking-grade
changes. Joining uses shared OSM node identity, including junctions inside ways;
coordinate proximity alone does not create a connection.

Clear original-way continuity is preferred. Otherwise, compatible degree-two
connections join; branches require a unique, mutually selected same-name
continuation. Ambiguous forks, road/trail boundaries, extraction gaps and explicit
pedestrian direction/conditional restrictions, including conditional direction-key
variants, stop cross-source joining. Repeated nonzero physical edges split chains
without discarding source occurrences; edge-distinct loops remain supported. Motor
vehicle one-way restrictions alone do not stop pedestrian joining. Original IDs,
tags and source edge ranges are carried through elevation splitting; merged geometry
can intentionally change climb IDs on a rebuild.

Explicit `sac_scale` values `demanding_mountain_hiking`, `alpine_hiking`,
`demanding_alpine_hiking`, and `difficult_alpine_hiking` (T3–T6) are excluded before
joining. `strolling`, T1/T2 and untagged/unknown difficulty follow the normal
pedestrian-access rules. Accessible outdoor `highway=steps` ways are included as
trails and can join connected paths under the same conservative rules. The 200 m /
5% minimums apply to the resulting climb, not each individual flight of steps; a
climb made only of steps needs 5% and at least 20 m gain instead of 200 m. That
steps-only minimum applies only where the terrain can measure the staircase: no
section may be a tunnel (`tunnel` other than `no` or `building_passage`, whose steps
stay at street level), every node needs a finite elevation of at least −500 m (lower
values are terrain voids), and the average gradient must not exceed 100% (45°). A
staircase that fails these checks must meet the normal 200 m / 5% minimums instead.
Climbs with any steps section store `has_steps` (tile property `steps`). Separately mapped
pavements (`footway=sidewalk`) are classed as `highway=sidewalk` roads with a
pavement and never join trails.
Steps keep the access, indoor/area and hiking-difficulty exclusions above.
Elevation comes from the selected terrain source; step counts do not infer height.

Eligibility code is part of the [workflow's](workflow.md) ownership-audit code hash, so
changing the rules reruns the audit on the next build.

## Climb places

`vertfinder-pipeline places` adds a `climb_places` table (`way_id`, `locality`, `area`,
`route`) to a finished database, so it runs after a local build or regional assembly
without rebuilding. Pass every OSM extract the database covers with repeated `--osm-file`;
rerunning replaces the table.

- **locality:** the nearest named `place` node within 10 km, with distance divided by a
  weight (city/town 3, suburb/village 2, hamlet/neighbourhood/quarter 1) so a suburb
  beats a farther city centre.
- **area:** the smallest named park, nature reserve, common, wood, forest, heath,
  recreation ground, national park or class 2/5/6 protected area (UK national parks,
  National Landscapes, US National Forests) containing the climb's midpoint. Other
  protected areas such as SSSIs are ignored.
- **route:** a walking, running or cycling route relation containing the climb's base OSM
  way (the `way_id` before `_`), preferring national/regional networks; unnamed
  NCN routes become `NCN <ref>`.

Names use `name:en` where present, so Welsh and non-UK places read in English.

Vertfinder shows these as each climb's `place` and names unnamed climbs from them, e.g. "Footpath in
Leigh Woods".

## City hubs

`vertfinder-pipeline hubs` writes the tables behind Vertfinder's "Hills to run in {city}" pages
into a database that already has `climb_places`. Pass the same extracts as `places`; rerunning
replaces the tables.

- **Candidates:** `place` nodes tagged city, town, suburb or borough with a name that has a Latin
  slug. Cities always qualify, towns need 50,000 people and suburbs or boroughs 150,000. A missing
  `population` falls back to the node's Wikidata population, cached in `--wikidata-cache` so
  reruns don't query Wikidata again.
- **Climbs:** within 10 km of a city or 6 km of anything else; excluding `service`, `road` and
  `sidewalk` ways and busy roads (motorway to secondary) without a pavement; at least 15 m gain
  and at most 25%. A hub needs 20 such climbs.
- **Sections:** trail (footway, path, track, bridleway, cycleway, steps), pavement or road. Each
  section with at least 3 climbs keeps its top 5 by hardness, gain² ÷ distance.
- **Duplicates:** places are taken largest first. A place is skipped when one with the same slug
  within 3 km is already a hub, or when its picks overlap an existing hub's by half or more.
  Slugs that still clash get the extract name, then the OSM node ID, appended.

`hubs` has one row per hub (with its biggest climb by gain), `hub_climbs` the ranked picks per
section and `hub_facts` the climb count per section plus the top 5 localities, areas and routes.

## Outputs

`climbs.db` holds one `climbs` row per climb (distance, bucketed average gradient,
grade-adjusted distance, midpoint, pavement and steps flags), a `climbs_rtree` index
over midpoints and `way_geometry` with each climb's segments and gradients.

`climb_traffic_evidence` holds ordered JSON parts for climbs with OSM source lineage.
Each part records the source way ID, the existing pavement flag and selected OSM tags.
The `start` and `end` offsets identify boundary nodes in stored `way_geometry` order.
The `source_start` and `source_end` offsets count up in original OSM node order.
The `reversed` flag indicates when stored geometry traverses the source backwards.
If an API consumer reorients the climb uphill, it must also account for that reversal.
Tags retain their source orientation and original values, including conditional
speed limits and side-specific pavement tags. The pipeline stores separately mapped
pavements with its normalised `highway=sidewalk` classification. An omitted tag records missing evidence.
Extraction rejects duplicate copies of an OSM way that disagree on a retained tag.
Older databases can lack the table, and assemblies can contain climbs without an
evidence row. When duplicate climb IDs have identical geometry and summary data,
assembly keeps the available evidence if one copy lacks it. It rejects conflicting
evidence if both copies have it because there is no basis to choose between them.
This data records mapped features and access tags, with field conditions and traffic
levels still unknown.

`vertfinder-pipeline tiles` writes `gradients-ways.geojson` with one feature per climb for tippecanoe.
Climbs under 500 m or 5% appear from zoom 14 in dense areas. In sparse areas they
are included from the archive minimum of zoom 10 and carry a `sparse` flag. A climb
is sparse when its midpoint's zoom-13 tile and the eight neighboring tiles contain
40 or fewer climb midpoints combined. Don't pass `--drop-*-as-needed`
to tippecanoe: an oversized tile should fail the build rather than silently drop climbs.
