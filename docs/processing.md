# Processing and eligibility

## Elevation processing

Viewfinder Panoramas' **1 arcsecond** collection is the default. Builds fetch only
the required 3601 × 3601 HGT entries from regional ZIPs using HTTP Range, caching
them in `viewfinder_tiles/`. Missing 1″ coverage fails explicitly; there is no
silent 3″ or alternative-source fallback. The collection is not globally complete.

Explicit `--elevation-source copernicus` retains Copernicus GLO-30 AWS 2021 and its
`copernicus_tiles/` cache. `--elevation-cache PATH` selects another cache. Sampling uses each
tile's real transform, including latitude-dependent longitude resolution. Pixel nodata
remains NaN; missing point coverage fails explicitly. At a covered outer boundary where
neighbor data cannot complete the bilinear kernel, a nearest-pixel fallback is logged.
There is no country-wide Copernicus mosaic and `srtm_uk.tif` is not required.

```bash
env/bin/python -m pipeline --skip-download --elevation-cache viewfinder_tiles
# Optional prefetch for UK bounds:
env/bin/python -m pipeline --download-elevation
# Explicit Copernicus for regions outside Viewfinder 1″ coverage:
env/bin/python -m pipeline --skip-download --elevation-source copernicus
# Explicit legacy Skadi (nearest-pixel raster):
env/bin/python -m pipeline --download-elevation --elevation-source skadi
env/bin/python -m pipeline --skip-download --elevation-source skadi
```

`--skip-download` skips only OSM downloading, not missing elevation tiles. Skadi uses
`srtm_tiles/` and the merged `srtm_uk.tif`; the Copernicus cache is unused for Skadi.
The selected source/version and valid-sample coverage are printed during processing.
Changing the default does not rewrite existing `climbs.db` or PMTiles: rebuild and
validate the data before activating it. Hill thresholds and direction splitting are unchanged.

After direction splitting, both local and disk-backed regional builds select steep
cores using original node boundaries, scoring ascent above 3% consistently uphill.
Candidate storage is bounded by the chain size. Candidates must meet
the existing 200 m / 5% minimums using storage's rounded segments and bucketed
statistics. The best core keeps the parent ID; further eligible runs become
separate climbs. Flat leftovers are not published. Disk-backed builds apply this
per chain and report the resulting count as `trimmed_ways`. The exact writer
statistics are checked before accepting each core, including merged-segment mode.

New local/regional databases store `dataset_metadata` provenance for source IDs,
the `native-node-v1` core model and source completeness. Assembly combines source
credits. Legacy databases without provenance remain unknown rather than being
attributed to the current default. Regional graph batches pin sampled tile hashes
with stored heights, rejecting changed tiles or a source switch on continuation.

Use the [regional build runner](regional-builds.md) for isolated, resource-monitored
builds. The local processor deletes and recreates its selected output database.

## Climb joining and trail eligibility

Hill eligibility requires at least **200 m** and **5% average gradient**. Connected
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
can intentionally change hill IDs on a rebuild.

Explicit `sac_scale` values `demanding_mountain_hiking`, `alpine_hiking`,
`demanding_alpine_hiking`, and `difficult_alpine_hiking` (T3–T6) are excluded before
joining. `strolling`, T1/T2 and untagged/unknown difficulty retain the existing
pedestrian-access rules. Accessible outdoor `highway=steps` ways are included as
trails and can join connected paths under the same conservative rules. The 200 m /
5% minimums apply to the resulting climb, not each individual flight of steps; a
climb made only of steps needs 5% and at least 20 m gain instead of 200 m. Climbs
with any steps section store `has_steps` (tile property `steps`). Separately mapped
pavements (`footway=sidewalk`) are classed as `highway=sidewalk` roads with a
pavement and never join trails.
Steps retain the access, indoor/area and hiking-difficulty exclusions above.
Elevation comes from the selected terrain source; step counts do not infer height.
Existing databases and tiles must be rebuilt together to include these climbs.
Changing eligibility also invalidates the previous processing-group ownership audit;
revalidate groups before a new multi-region batch.

## Climb places

`python -m pipeline.places` adds a `climb_places` table (`way_id`, `locality`, `area`,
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
