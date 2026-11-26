# Workflow

Countries and multi-region datasets are built by one [Snakemake](https://snakemake.readthedocs.io/)
workflow driven by one YAML config. It goes from dated OSM downloads (or local extracts) to a
combined `climbs.db` and `gradients.pmtiles`, using the same climb rules as the
[processor](processing.md). Builds keep the road graph on disk, so a country fits in a few GiB
of RAM.

```bash
uv run snakemake --cores 4 --configfile config/config.yaml
```

Run it from the directory that should hold `results/` and `resources/` (usually the checkout).
`config/config.yaml` builds the United Kingdom from a pinned Geofabrik extract.
Add `--dry-run` to see what would run and why, and target a single file (for example
`results/regions/united-kingdom/report.json`) to build only part of the graph.

## Config

```yaml
elevation_source: viewfinder          # default for every group: viewfinder | copernicus
elevation_cache: resources/elevation  # tiles go in <elevation_cache>/<source>, shared by all groups
min_free_disk_gib: 30                 # stop a stage when free disk falls below this
max_rss_gib: 6                        # stop a stage whose process group exceeds this RSS
stage_max_rss_gib:                    # optional per-stage overrides of max_rss_gib
  places: 10
places: true                          # add place names and city hubs to the combined climbs.db
sources:
  united-kingdom:
    url: https://download.geofabrik.de/europe/united-kingdom-261014.osm.pbf
    bytes: 2000000000
    md5: 0123456789abcdef0123456789abcdef
  ireland-and-northern-ireland:
    url: https://download.geofabrik.de/europe/ireland-and-northern-ireland-261014.osm.pbf
    bytes: 300000000
    md5: 0123456789abcdef0123456789abcdef
  rhone-alpes-local:
    path: data/rhone-alpes.osm.pbf
groups:
  uk-ireland:
    sources: [united-kingdom, ireland-and-northern-ireland]
    snapshot: "2026-10-14T20:21:12Z"
  chamonix:
    sources: [rhone-alpes-local]
    coverage: config/chamonix.geojson
    context_degrees: 0.05
    elevation_source: copernicus
```

| Key | Default | Meaning |
|---|---|---|
| `elevation_source` | `viewfinder` | Elevation model for groups that don't set their own |
| `elevation_cache` | `resources/elevation` | Shared elevation tile cache, one subdirectory per source |
| `min_free_disk_gib` | `30` | Free-disk reserve checked before and during every heavy stage |
| `max_rss_gib` | `6` | Hard stop for one stage's process group; also the memory each heavy job reserves |
| `stage_max_rss_gib.<rule>` | | Replaces `max_rss_gib` for one rule, for example `group_input` or `places` |
| `places` | `true` | Name places and write [city hubs](processing.md#city-hubs) in the combined database; `false` copies it unchanged |
| `sources.<id>` | | Either `url` + `bytes` + `md5` (a dated `-YYMMDD.osm.pbf` HTTPS URL) or `path` |
| `groups.<id>.sources` | | One or more source IDs built together |
| `groups.<id>.snapshot` | | Required when any of the group's sources is a `url` |
| `groups.<id>.coverage` | | GeoJSON polygon; the group is cut to whole ways intersecting it |
| `groups.<id>.context_degrees` | `0.05` | Buffer around `coverage`; only allowed with `coverage` |
| `groups.<id>.elevation_source` | top-level value | Per-group elevation model |

IDs are lowercase letters, digits, `_` and `-`, starting with a letter or digit. Unknown keys,
malformed MD5s and timestamps, unknown source references and `context_degrees` without
`coverage` fail before anything runs, naming the offending ID.

Relative `path` and `coverage` values resolve against the directory Snakemake runs in, as
usual for Snakemake, not against the config file's directory.

### Groups and snapshots

A group is the unit that gets built. Sources that share roads (neighbouring countries whose
extracts overlap at the border) must be in the same group, or the same border road becomes
different climbs in each build. Groups must not overlap: a coverage group cut from an area
that another group already builds in full fails the ownership audit. A group is prepared in one
of three ways:

- one source, no coverage: the source is used as it is;
- several sources, no coverage: their highways are merged (`prepare-extract --all-highways`);
- any sources with coverage: whole ways intersecting the buffered polygon are extracted.

Snapshots are per group, so groups from different dates can be combined. Every downloaded
source is checked against its group's `snapshot` after download, and every group input is
checked again before its graph is built; a mismatch fails naming the group and both timestamps.
A source can feed several groups (two cities cut from one country download); those groups must
agree on its snapshot. Local `path` sources are not pinned to a date (Geofabrik `-latest` files
change daily). Their header timestamp is recorded in the reports, or `null` for files without one
(BBBike or hand-made extracts), and sources merged into one group must still have the same
timestamp.

The ownership audit proves that no running-eligible way or node is shared between groups. It
runs first (highest priority) and must pass before regions are combined. With several cores, a
region graph can start alongside it; a failed audit stops the run and nothing is combined.

### Production build

`config/full.yaml` builds the dataset Vertfinder serves: 9 groups from 20 Geofabrik extracts.

| Group | Extracts | Coverage |
|---|---|---|
| `europe-west` | United Kingdom, Ireland and Northern Ireland, France, Switzerland, Austria | Full extracts |
| `pacific-north-america` | British Columbia, Washington, Oregon, California | Full extracts |
| `colorado` | Colorado | Full extract |
| `northeast-us` | New Jersey, New York, Massachusetts | `northeast-us.geojson` |
| `chicago` | Illinois, Indiana | `chicago.geojson` |
| `berlin-brandenburg` | Brandenburg | `berlin-brandenburg.geojson` |
| `tokyo` | Chūbu, Kantō | `tokyo.geojson` |
| `sydney` | New South Wales | `sydney.geojson`, Copernicus elevation |
| `cape-town` | South Africa | `cape-town.geojson`, Copernicus elevation |

`europe-west` is one group because its extracts share border roads. The polygons in
`config/coverage/` cut each city group to the area the site covers. `northeast-us.geojson`
joins three shapes: a New Jersey–New York City polygon and Geofabrik's outlines of New York and
Massachusetts, so the rest of New Jersey is left out.

To move to a newer snapshot, change every URL to Geofabrik's new dated `-YYMMDD.osm.pbf` file,
update its `bytes` and `md5` (from the `.md5` file published next to it), and set each group's
`snapshot` to the extract's replication timestamp (`timestamp` in the region's
`-updates/state.txt`). Run it with the command in [Memory and disk](#memory-and-disk).

## Rules and outputs

```text
download ─┐
          ├─ group_input ─┬─ audit ─────────────────────────────────┐
local ────┘               └─ graph → elevations → database → way_geojson → pmtiles → region_report
                                                                                        │
                                       merge (all regions + audit) → places → way_geojson → pmtiles → combined_report
```

| Path | Contents |
|---|---|
| `resources/osm/<source>.osm.pbf` | Verified downloads (a `.partial` beside it resumes an interrupted download) |
| `resources/wikidata-population.json` | Wikidata populations for city hubs; delete it to refetch |
| `results/groups/<group>/input.osm.pbf` | Merged or extracted group input (only for multi-source or coverage groups) |
| `results/ownership.json` | Ownership audit report |
| `results/regions/<group>/` | `climbs.db`, `gradients-ways.geojson`, `gradients.pmtiles`, `report.json` |
| `results/regions/<group>/stages/<stage>.json` | Each stage's record: counts, timings, input provenance, resources |
| `results/combined/` | The deployable dataset: `climbs.db`, `gradients-ways.geojson`, `gradients.pmtiles`, `report.json` |
| `results/logs/` | One log per job |

Deploy `results/combined/`. Its `report.json` has `status: completed`, `tile_status`,
`hill_count` and `artifacts` with the `sha256` and `bytes` of `climbs.db` and `gradients.pmtiles`,
plus validation checks, tool versions, options, stage timings and peak RSS.

The graph and heights databases and the merge staging databases are temporary: Snakemake deletes
them once nothing needs them. A region with no qualifying climbs gets `tile_status: empty` and a
zero-byte `gradients.pmtiles` placeholder.

## Reruns

Snakemake decides what to rerun. A job reruns when its output is missing or incomplete, an
input is newer, the set of inputs changed, or a param changed. Every stage has a `code` param:
a hash of the package modules it imports (following imports transitively), the package data it
reads, `uv.lock`, the Python version and the external tools it uses (tippecanoe for tiles, Node
and `pmtiles` for validation). Editing climb code therefore reruns the affected stages and
everything after them; nothing is reused on the strength of a stale result.

- Rerunning the same command after success does nothing.
- Adding a group builds that group, reruns the audit and recombines; other groups are not rebuilt.
- Changing one group's `elevation_source`, `coverage` or `snapshot` rebuilds that group and recombines.
- Changing `max_rss_gib`, `stage_max_rss_gib` or `min_free_disk_gib` reruns nothing; the new limits apply to the next job that runs.
- An interrupted or failed stage restarts from the beginning of that stage. Its inputs survive:
  a failed elevation stage keeps `graph.sqlite`, and the next run starts at `elevations`.

Attempt directories, reuse pointers and elevation checkpoints from the old regional build
and assembly commands are not migrated; build again with the workflow.

## Memory and disk

Every heavy stage runs in its own process group under a monitor that samples its total RSS and
the free disk every second. Exceeding `max_rss_gib` or dropping below `min_free_disk_gib`
terminates the group and fails the job with the reason in its log.

That stop protects the machine; it doesn't schedule. Each heavy job also declares
`resources: mem_mb` equal to its RSS stop (`max_rss_gib`, or its `stage_max_rss_gib` entry), and
the default profile (`workflow/profiles/default/profile.yaml`) caps the total at 8192 MB, so a
plain `snakemake` runs one heavy job at a time. On a bigger machine raise the cap, for example
`--resources mem_mb=30000 --cores 4`, to run several countries at once. Snakemake lowers a
job's reservation to the total if it is larger (the RSS stop keeps the stage limit), so set the
cap to at least the largest `stage_max_rss_gib` to reserve the full amount.

Merging several countries into one group and naming places across every source need more than
the default: building France, the UK, Ireland, Switzerland and Austria as
one group peaked at 8.7 GiB in `group_input`, and `places` over 20 extracts at 6.9 GiB.
`config/full.yaml` sets `stage_max_rss_gib` to 12 GiB for `group_input` and 10 GiB for `places`,
so run the full build with a cap that reserves the largest of them:

```bash
uv run snakemake --configfile config/full.yaml --cores 4 --resources mem_mb=24576
```
