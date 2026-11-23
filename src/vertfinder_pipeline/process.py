"""
Vertfinder climb processor
==========================
Finds running climbs in an OSM extract and writes them to climbs.db, then builds
per-way map tiles from that database.

    vertfinder-pipeline process --osm-file bristol-latest.osm.pbf --output-dir build
    vertfinder-pipeline tiles --output-dir build
    tippecanoe -o build/gradients.pmtiles -Z10 -z16 --layer=gradients build/gradients-ways.geojson

Elevation tiles are fetched on demand. Prefetch them for an area with
`vertfinder-pipeline download-elevation --bbox W S E N`. Use the Snakemake workflow (docs/workflow.md) for large areas.
"""

import array
import json
import math
import sqlite3
import tempfile
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path

import numpy as np
import osmium
from tqdm import tqdm

from .elevation_sources import download_copernicus_tiles, lookup_copernicus_elevations
from .files import validate_output_paths
from .gap_model import gap_dist
from .models import (
    Bounds,
    Coordinate,
    Float32Array,
    Float64Array,
    Floats,
    SegmentFeature,
    StoredSegment,
    TagLookup,
    TileFeature,
    TileProperties,
    Way,
    WayId,
)
from .way_chaining import chain_ways, slice_source_parts, source_properties

# ── Config ─────────────────────────────────────────────────────────────────────

DEFAULT_ELEVATION_SOURCE = 'viewfinder'
DEFAULT_MIN_PROMINENCE_M = 5.0
OUT_CLIMBS_DB = Path('climbs.db')
OUT_WAYS_GEOJSON = Path('gradients-ways.geojson')

AVG_GRAD_BUCKET_M = 100

OVERVIEW_MIN_DIST_M = 500
OVERVIEW_MIN_GRAD = 5.0
DETAIL_MINZOOM = 14

HIGHWAY_TYPES = {
    'primary',
    'secondary',
    'tertiary',
    'unclassified',
    'residential',
    'living_street',
    'service',
    'road',
    'path',
    'track',
    'cycleway',
    'bridleway',
    'footway',
    'steps',
}

CLIMB_MIN_DIST_M = 200
CLIMB_MIN_GRAD = 5.0
STEPS_MIN_GAIN_M = 20
CLIMB_CORE_MIN_GRAD = 3.0

NO_ACCESS = {'private', 'no', 'customers', 'emergency', 'delivery', 'military', 'agricultural', 'forestry', 'permit'}
FOOT_ALLOWED = {'yes', 'designated', 'permissive'}
EXCLUDED_SERVICE = {'parking_aisle', 'driveway', 'drive-through'}
EXCLUDED_FOOTWAY = {'crossing', 'traffic_island', 'link', 'access_aisle'}
PAVEMENT_PRESENT = {'both', 'left', 'right', 'yes', 'separate'}
SIDEWALK_KEYS = ('sidewalk', 'sidewalk:both', 'sidewalk:left', 'sidewalk:right')
EXCLUDED_SAC_SCALES = {
    'demanding_mountain_hiking',
    'alpine_hiking',
    'demanding_alpine_hiking',
    'difficult_alpine_hiking',
}
SOURCE_TAG_KEYS = {
    'highway',
    'name',
    'surface',
    'access',
    'foot',
    'sac_scale',
    'bridge',
    'tunnel',
    'layer',
    'oneway',
}
SOURCE_TAG_PREFIXES = ('access:', 'foot:', 'oneway:')


# ── Helpers ────────────────────────────────────────────────────────────────────


def is_runnable_way(tags: TagLookup) -> bool:
    if tags.get('sac_scale') in EXCLUDED_SAC_SCALES:
        return False
    foot = tags.get('foot')
    if foot in NO_ACCESS:
        return False
    if tags.get('access') in NO_ACCESS and foot not in FOOT_ALLOWED:
        return False
    if tags.get('service') in EXCLUDED_SERVICE or tags.get('footway') in EXCLUDED_FOOTWAY:
        return False
    return tags.get('indoor') != 'yes' and tags.get('area') != 'yes'


def highway_of(tags: TagLookup) -> str | None:
    if tags.get('highway') == 'footway' and tags.get('footway') == 'sidewalk':
        return 'sidewalk'
    return tags.get('highway')


def has_pavement(tags: TagLookup) -> bool:
    return highway_of(tags) == 'sidewalk' or any(tags.get(k) in PAVEMENT_PRESENT for k in SIDEWALK_KEYS)


def has_steps(w: Way) -> bool:
    return w['highway'] == 'steps' or any(part['tags'].get('highway') == 'steps' for part in w.get('source_parts', ()))


def all_steps(w: Way) -> bool:
    return w['highway'] == 'steps' and all(part['tags'].get('highway') == 'steps' for part in w.get('source_parts', ()))


def meets_climb_minimum(dist_m: float, avg_grad: float, steps_only: bool = False) -> bool:
    if steps_only:
        return avg_grad >= CLIMB_MIN_GRAD and dist_m * avg_grad / 100 >= STEPS_MIN_GAIN_M
    return dist_m >= CLIMB_MIN_DIST_M and avg_grad >= CLIMB_MIN_GRAD


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000
    f1, f2 = math.radians(lat1), math.radians(lat2)
    df = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(df / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def gradient_color(pct: float) -> str:
    a = abs(pct)
    if a < 3:
        return '#2d9c5a'
    if a < 6:
        return '#e0a800'
    if a < 10:
        return '#e8590c'
    if a < 15:
        return '#c1121f'
    return '#6a1b9a'


# ── Elevation tiles ────────────────────────────────────────────────────────────


def download_elevation(
    bounds: Bounds, source: str = DEFAULT_ELEVATION_SOURCE, cache_dir: Path | None = None
) -> list[Path]:
    from .elevation_sources import default_cache

    cache_dir = cache_dir if cache_dir is not None else default_cache(source)
    if source == 'viewfinder':
        from .viewfinder import download_viewfinder_tiles

        return download_viewfinder_tiles(bounds, cache_dir)
    if source == 'copernicus':
        return download_copernicus_tiles(bounds, cache_dir)
    raise ValueError(f'Unknown elevation source: {source}')


def lookup_elevations(
    node_lat: Floats, node_lon: Floats, source: str | None = None, cache_dir: Path | None = None
) -> Float32Array:
    source = source or DEFAULT_ELEVATION_SOURCE
    from .elevation_sources import default_cache, make_sampler

    cache_dir = cache_dir if cache_dir is not None else default_cache(source)
    if source == 'viewfinder':
        print(f'[elev] Viewfinder Panoramas 1 arcsecond; bilinear sampling; cache: {cache_dir}')
        return make_sampler(source, cache_dir).sample(node_lat, node_lon)
    if source == 'copernicus':
        return lookup_copernicus_elevations(node_lat, node_lon, cache_dir)
    raise ValueError(f'Unknown elevation source: {source}')


# ── Parse OSM ways ─────────────────────────────────────────────────────────────


class WayHandler(osmium.SimpleHandler):
    """Collects way metadata plus each way's raw (OSM node id, lat, lon) list.

    The per-way list is a plain list of node values
    (cheap to build inside osmium's per-way callback), rather than writing node-by-node
    into shared cross-way buffers as ways stream by: building shared array.array buffers
    with tens of thousands of small .extend() calls interleaved with osmium's own C
    callback traffic measured ~2x higher RSS than this deferred approach, even though the
    final data held is smaller either way. extract_ways() does the flatten-and-dedupe
    pass in one bulk sweep after parsing finishes, outside the osmium callback entirely.
    """

    def __init__(self, bbox: Bounds | None = None) -> None:
        super().__init__()
        self.ways: list[Way] = []
        self.raw_nodes: list[list[tuple[int, float, float]]] = []
        self.bbox = bbox
        self._seen = 0

    def way(self, w: osmium.osm.Way) -> None:
        hw = w.tags.get('highway')
        if hw not in HIGHWAY_TYPES or not is_runnable_way(w.tags):
            return
        nodes: list[tuple[int, float, float]] = []
        ranges: list[tuple[int, int, int, int]] = []
        last_ordinal: int | None = None
        run_start = run_source_start = 0
        for ordinal, n in enumerate(w.nodes):
            if not n.location.valid():
                continue
            lat, lon = n.location.lat, n.location.lon
            if self.bbox:
                west, south, east, north = self.bbox
                if not (south <= lat <= north and west <= lon <= east):
                    continue
            if last_ordinal is None:
                run_source_start = ordinal
            elif ordinal != last_ordinal + 1:
                if len(nodes) - 1 > run_start:
                    ranges.append((run_start, len(nodes) - 1, run_source_start, last_ordinal))
                run_start = len(nodes)
                run_source_start = ordinal
            nodes.append((n.ref, lat, lon))
            last_ordinal = ordinal
        if len(nodes) < 2 or last_ordinal is None:
            return
        if len(nodes) - 1 > run_start:
            ranges.append((run_start, len(nodes) - 1, run_source_start, last_ordinal))
        source_tags = {
            key: value
            for key, value in dict(w.tags).items()
            if key in SOURCE_TAG_KEYS or key.startswith(SOURCE_TAG_PREFIXES)
        }
        highway = highway_of(w.tags)
        if highway is None:
            return
        source_tags['highway'] = highway
        pavement = has_pavement(w.tags)
        self.ways.append(
            {
                'id': w.id,
                'name': w.tags.get('name') or '',
                'highway': highway,
                'nodes': [],
                'pavement': pavement,
                'source_parts': [
                    {
                        'way_id': w.id,
                        'start': start,
                        'end': end,
                        'source_start': source_start,
                        'source_end': source_end,
                        'reversed': False,
                        'tags': source_tags,
                        'pavement': pavement,
                    }
                    for start, end, source_start, source_end in ranges
                ],
            }
        )
        self.raw_nodes.append(nodes)
        self._seen += 1
        if self._seen % 100_000 == 0:
            print(f'    {self._seen:,} ways read…', end='\r', flush=True)


def _parse_ways(osm_file: Path, bbox: Bounds | None) -> WayHandler:
    """Parse with progressively less memory-hungry node indexes, ending with a disk-backed one."""
    errors: list[str] = []
    for index in ('flex_mem', 'sparse_mem_array', 'dense_file_array'):
        handler = WayHandler(bbox=bbox)
        try:
            if index == 'dense_file_array':
                with tempfile.TemporaryDirectory(dir=osm_file.parent, prefix='.node-index-') as scratch:
                    handler.apply_file(str(osm_file), locations=True, idx=f'{index},{Path(scratch) / "nodes.idx"}')
            else:
                handler.apply_file(str(osm_file), locations=True, idx=index)
            return handler
        # osmium reports both index allocation failures and malformed input as RuntimeError.
        except (MemoryError, RuntimeError) as error:
            errors.append(f'{index}: {type(error).__name__}: {error}')
    raise RuntimeError(f'Failed to parse OSM file {osm_file}: ' + '; '.join(errors))


def extract_ways(osm_path: str | Path, bbox: Bounds | None = None) -> tuple[list[Way], Float64Array, Float64Array]:
    """Highway ways and their deduplicated node coordinates; bbox is (west, south, east, north)."""
    osm_file = Path(osm_path)
    if not osm_file.is_file():
        raise ValueError(f'OSM file not found: {osm_file}')
    print(f'Parsing {osm_file} …')
    if bbox:
        print(f'      Filtering to bbox (W, S, E, N) {bbox}')
    handler = _parse_ways(osm_file, bbox)

    total_occurrences = sum(len(nodes) for nodes in handler.raw_nodes)
    print(f'\n    {len(handler.ways):,} highway ways | {total_occurrences:,} node references')
    print('    Flattening and deduplicating nodes …')

    all_refs = array.array('q')  # OSM node ids (int64 — exceed uint32 range)
    all_lats = array.array('d')
    all_lons = array.array('d')
    spans = []
    for index, raw in enumerate(handler.raw_nodes):
        start = len(all_refs)
        for ref, lat, lon in raw:
            all_refs.append(ref)
            all_lats.append(lat)
            all_lons.append(lon)
        spans.append((start, len(all_refs)))
        handler.raw_nodes[index] = []

    refs = np.frombuffer(all_refs, dtype=np.int64)
    unique_refs, first_idx, inverse = np.unique(refs, return_index=True, return_inverse=True)
    lats_all = np.frombuffer(all_lats, dtype=np.float64)
    lons_all = np.frombuffer(all_lons, dtype=np.float64)
    node_lat = lats_all[first_idx]
    node_lon = lons_all[first_idx]

    for w, (start, end) in zip(handler.ways, spans, strict=True):
        w['nodes'] = array.array('I', inverse[start:end])

    print(f'    {len(unique_refs):,} unique nodes')
    return handler.ways, node_lat, node_lon


# ── Chain connected ways ───────────────────────────────────────────────────────


def merge_connected_ways(ways: Sequence[Way]) -> list[Way]:
    result = chain_ways(ways)
    print(f'    {len(result):,} ways after chaining ({len(ways):,} input ways)')
    return result


# ── Split ways at elevation direction changes ──────────────────────────────────


def split_ways_at_direction_changes(
    ways: Iterable[Way], node_elev: Floats, min_prominence_m: float = DEFAULT_MIN_PROMINENCE_M, *, quiet: bool = False
) -> list[Way]:
    """Split ways at local elevation extrema with sufficient prominence.

    A road that climbs then descends (or vice versa) becomes two separate ways,
    each with its own wayId, wayDist, and wayAvgGrad in the tile data.

    min_prominence_m: a direction reversal must exceed this many metres of
    elevation change before being treated as a genuine new climb/descent.
    Too small → spurious splits on elevation noise; too large → misses real reversals.
    """

    def find_split_node_indices(nodes: Sequence[int]) -> list[int]:
        valid: list[tuple[int, float]] = []
        for i, n in enumerate(nodes):
            e = node_elev[n]
            if not math.isnan(e):
                valid.append((i, float(e)))

        if len(valid) < 4:
            return []

        split_idxs: list[int] = []
        last_ext_vi = 0
        last_ext_elev = valid[0][1]
        direction = 0  # 0=unknown, 1=ascending, -1=descending

        for vi in range(1, len(valid)):
            curr_elev = valid[vi][1]

            if direction == 0:
                if curr_elev - last_ext_elev >= min_prominence_m:
                    direction = 1
                    last_ext_vi = vi
                    last_ext_elev = curr_elev
                elif last_ext_elev - curr_elev >= min_prominence_m:
                    direction = -1
                    last_ext_vi = vi
                    last_ext_elev = curr_elev

            elif direction == 1:  # ascending — track the peak
                if curr_elev >= last_ext_elev:
                    last_ext_vi = vi
                    last_ext_elev = curr_elev
                elif last_ext_elev - curr_elev >= min_prominence_m:
                    split_idxs.append(valid[last_ext_vi][0])
                    direction = -1
                    last_ext_vi = vi
                    last_ext_elev = curr_elev

            else:  # descending — track the valley
                if curr_elev <= last_ext_elev:
                    last_ext_vi = vi
                    last_ext_elev = curr_elev
                elif curr_elev - last_ext_elev >= min_prominence_m:
                    split_idxs.append(valid[last_ext_vi][0])
                    direction = 1
                    last_ext_vi = vi
                    last_ext_elev = curr_elev

        return split_idxs

    result: list[Way] = []
    split_count = 0

    for w in ways:
        nodes = w['nodes']
        split_idxs = find_split_node_indices(nodes)

        if not split_idxs:
            result.append(w)
            continue

        # The extremum node is shared: end of one sub-way, start of the next.
        boundaries = [0, *split_idxs, len(nodes) - 1]
        sub_ways = [
            sub_way(w, f'{w["id"]}_{i}', boundaries[i], boundaries[i + 1])
            for i in range(len(boundaries) - 1)
            if boundaries[i + 1] > boundaries[i]
        ]

        if len(sub_ways) <= 1:
            result.append(w)
        else:
            result.extend(sub_ways)
            split_count += len(sub_ways) - 1

    if not quiet:
        print(f'    {split_count:,} direction-change splits → {len(result):,} ways total')
    return result


def sub_way(w: Way, way_id: WayId, start: int, end: int) -> Way:
    child: Way = {
        'id': way_id,
        'name': w['name'],
        'highway': w['highway'],
        'nodes': w['nodes'][start : end + 1],
        'pavement': w['pavement'],
    }
    if 'source_parts' in w:
        parts = slice_source_parts(w['source_parts'], start, end)
        child['source_parts'] = parts
        if parts:
            properties = source_properties(parts)
            child['name'], child['highway'], child['pavement'] = (
                properties['name'],
                properties['highway'],
                properties['pavement'],
            )
    return child


# ── Trim ways to their steep cores ─────────────────────────────────────────────


def way_segments(w: Way, node_lat: Floats, node_lon: Floats, node_elev: Floats) -> list[tuple[int, float, float]]:
    """Storage's segments of a way as (end node index, gradient × distance, distance)."""
    segments, end = [], 0
    for f in way_features(w, node_lat, node_lon, node_elev):
        coords = f['geometry']['coordinates']
        end += len(coords) - 1
        dist = segment_dist(coords)
        segments.append((end, f['properties']['gradient'] * dist, dist))
    return segments


def trim_ways_to_climb_cores(
    ways: Iterable[Way],
    node_lat: Floats,
    node_lon: Floats,
    node_elev: Floats,
    min_grad: float = CLIMB_CORE_MIN_GRAD,
    *,
    quiet: bool = False,
) -> list[Way]:
    from .climb_cores import trim_ways

    return trim_ways(ways, node_lat, node_lon, node_elev, min_grad, quiet=quiet)


# ── Segment features ───────────────────────────────────────────────────────────


def _make_feature(coords: list[Coordinate], grad: float, w: Way) -> SegmentFeature:
    return {
        'type': 'Feature',
        'geometry': {'type': 'LineString', 'coordinates': coords},
        'properties': {
            'gradient': grad,
            'highway': w['highway'],
            'name': w['name'],
            'wayId': w['id'],
            # Placeholders — filled in by annotate_way_stats after all segments built
            'wayDist': 0.0,
            'wayAvgGrad': 0.0,
            'wayGapDist': 0.0,
        },
    }


def segment_dist(coords: Sequence[Sequence[float]]) -> float:
    c1, c2 = coords[0], coords[-1]
    return haversine(c1[1], c1[0], c2[1], c2[0])


def bucketed_avg_grad(grad_dists: Sequence[tuple[float, float]], window: float = AVG_GRAD_BUCKET_M) -> float:
    # Signed gradients are averaged within each bucket first so short-segment elevation noise cancels.
    total = sum(d for _, d in grad_dists)
    if total <= 0:
        return 0.0
    ordered = grad_dists if sum(g * d for g, d in grad_dists) >= 0 else list(reversed(grad_dists))
    acc = bucket_grad_dist = bucket_dist = 0.0
    for i, (grad, dist) in enumerate(ordered):
        bucket_grad_dist += grad * dist
        bucket_dist += dist
        if bucket_dist >= window or i == len(ordered) - 1:
            acc += abs(bucket_grad_dist)
            bucket_grad_dist = bucket_dist = 0.0
    return acc / total


def annotate_way_stats(features: Sequence[SegmentFeature]) -> None:
    """Compute per-way totals across ALL segments and write them back onto each feature."""
    by_way: dict[WayId, list[tuple[float, float]]] = {}
    for f in features:
        grad_dist = (f['properties']['gradient'], segment_dist(f['geometry']['coordinates']))
        by_way.setdefault(f['properties']['wayId'], []).append(grad_dist)
    stats = {
        wid: (round(sum(d for _, d in gd), 1), round(bucketed_avg_grad(gd), 2), round(gap_dist(gd), 1))
        for wid, gd in by_way.items()
    }
    for f in features:
        p = f['properties']
        p['wayDist'], p['wayAvgGrad'], p['wayGapDist'] = stats[p['wayId']]


# ── Climbs database ────────────────────────────────────────────────────────────


def _way_midpoint(nodes: Sequence[int], node_lat: Floats, node_lon: Floats) -> tuple[float, float]:
    """Cumulative-distance midpoint of a way's node list."""
    coords = [(node_lat[i], node_lon[i]) for i in nodes]
    dists = [haversine(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1]) for i in range(len(coords) - 1)]
    total = sum(dists)
    if total == 0:
        return coords[0]
    half, acc = total / 2, 0.0
    for i, d in enumerate(dists):
        if acc + d >= half:
            ratio = (half - acc) / d if d > 0 else 0.0
            lat1, lon1 = coords[i]
            lat2, lon2 = coords[i + 1]
            return (lat1 + (lat2 - lat1) * ratio, lon1 + (lon2 - lon1) * ratio)
        acc += d
    return coords[-1]


def open_climbs_db(path: Path = OUT_CLIMBS_DB) -> sqlite3.Connection:
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.execute("""
        CREATE TABLE climbs (
            way_id   TEXT PRIMARY KEY,
            name     TEXT,
            highway  TEXT,
            dist_m   REAL,
            avg_grad REAL,
            pavement INTEGER NOT NULL,
            lat      REAL,
            lon      REAL,
            gap_dist_m REAL NOT NULL,
            has_steps INTEGER NOT NULL
        )
    """)
    db.execute('CREATE INDEX idx_climbs_filter ON climbs(dist_m, avg_grad)')
    db.execute('CREATE VIRTUAL TABLE climbs_rtree USING rtree(id, min_lat, max_lat, min_lon, max_lon)')
    db.execute("""
        CREATE TABLE way_geometry (
            way_id   TEXT PRIMARY KEY,
            geometry TEXT NOT NULL
        )
    """)
    return db


def write_climb_row(
    db: sqlite3.Connection, features: Sequence[SegmentFeature], w: Way, node_lat: Floats, node_lon: Floats
) -> None:
    """One summary row, search index entry and segment geometry per climb."""
    p = features[0]['properties']
    lat, lon = _way_midpoint(w['nodes'], node_lat, node_lon)
    cur = db.execute(
        'INSERT INTO climbs (way_id, name, highway, dist_m, avg_grad, pavement, lat, lon, gap_dist_m, has_steps)'
        ' VALUES (?,?,?,?,?,?,?,?,?,?)',
        (
            p['wayId'],
            p['name'],
            p['highway'],
            p['wayDist'],
            p['wayAvgGrad'],
            int(w['pavement']),
            float(lat),
            float(lon),
            p['wayGapDist'],
            int(has_steps(w)),
        ),
    )
    db.execute(
        'INSERT INTO climbs_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (?,?,?,?,?)',
        (cur.lastrowid, float(lat), float(lat), float(lon), float(lon)),
    )
    geometry = json.dumps(
        [{'coords': f['geometry']['coordinates'], 'gradient': f['properties']['gradient']} for f in features]
    )
    db.execute('INSERT INTO way_geometry (way_id, geometry) VALUES (?, ?)', (p['wayId'], geometry))


# ── Way tiles (one feature per way, from climbs.db) ─────────────────────────────


def _way_lines(segments: Iterable[StoredSegment]) -> list[list[Coordinate]]:
    lines: list[list[Coordinate]] = []
    for seg in segments:
        coords = seg['coords']
        if lines and lines[-1][-1] == coords[0]:
            lines[-1].extend(coords[1:])
        else:
            lines.append(list(coords))
    return lines


def _tile_way_id(way_id: str) -> WayId:
    return int(way_id) if way_id.isdigit() else way_id


def way_tile_features(
    way_id: str,
    highway: str,
    dist_m: float,
    avg_grad: float,
    pavement: int,
    steps: int,
    segments: Iterable[StoredSegment],
    gap_dist_m: float,
) -> list[TileFeature]:
    properties: TileProperties = {
        'wayId': _tile_way_id(way_id),
        'highway': highway,
        'wayDist': dist_m,
        'wayAvgGrad': avg_grad,
        'wayGapDist': gap_dist_m,
        'colorAvg': gradient_color(avg_grad),
        'pavement': bool(pavement),
        'steps': bool(steps),
    }
    in_overview = dist_m >= OVERVIEW_MIN_DIST_M and avg_grad >= OVERVIEW_MIN_GRAD
    features: list[TileFeature] = []
    for line in _way_lines(segments):
        feature: TileFeature = {
            'type': 'Feature',
            'geometry': {'type': 'LineString', 'coordinates': line},
            'properties': properties,
        }
        if not in_overview:
            feature['tippecanoe'] = {'minzoom': DETAIL_MINZOOM}
        features.append(feature)
    return features


def build_way_tiles_geojson(db_path: Path = OUT_CLIMBS_DB, out_path: Path = OUT_WAYS_GEOJSON) -> int:
    validate_output_paths([db_path], [out_path])
    written = 0
    with closing(sqlite3.connect(db_path)) as db, Path(out_path).open('w') as out:
        rows = db.execute("""
            SELECT c.way_id, c.highway, c.dist_m, c.avg_grad, c.pavement, c.has_steps, c.gap_dist_m, g.geometry
            FROM climbs c JOIN way_geometry g ON g.way_id = c.way_id
        """)
        out.write('{"type":"FeatureCollection","features":[')
        for way_id, highway, dist_m, avg_grad, pavement, steps, gap_dist_m, geometry in tqdm(
            rows, unit='way', desc='  Ways'
        ):
            for feature in way_tile_features(
                way_id, highway, dist_m, avg_grad, pavement, steps, json.loads(geometry), gap_dist_m
            ):
                if written:
                    out.write(',')
                out.write(json.dumps(feature, separators=(',', ':')))
                written += 1
        out.write(']}')
    return written


def way_features(w: Way, node_lat: Floats, node_lon: Floats, node_elev: Floats) -> list[SegmentFeature]:
    """Segment features for a way, one per node pair; pairs without a gradient extend their neighbour."""
    nodes = w['nodes']
    coords_ll = [(node_lat[i], node_lon[i]) for i in nodes]
    elevs = [float(node_elev[i]) for i in nodes]
    features: list[SegmentFeature] = []
    pending: list[Coordinate] = []

    for i in range(len(nodes) - 1):
        n1, n2 = coords_ll[i], coords_ll[i + 1]
        e1, e2 = elevs[i], elevs[i + 1]
        dist = 0 if math.isnan(e1) or math.isnan(e2) else haversine(n1[0], n1[1], n2[0], n2[1])

        if not dist:
            bridge = [n2[1], n2[0]]
            if features:
                features[-1]['geometry']['coordinates'].append(bridge)
            else:
                if not pending:
                    pending.append([n1[1], n1[0]])
                pending.append(bridge)
        else:
            coords = [[n1[1], n1[0]], [n2[1], n2[0]]]
            if pending:
                coords = pending + coords[1:]
                pending = []
            features.append(_make_feature(coords, round(((e2 - e1) / dist) * 100, 1), w))

    return features


def write_climb_if_qualifying(
    db: sqlite3.Connection, w: Way, node_lat: Floats, node_lon: Floats, node_elev: Floats
) -> bool:
    if not w.get('climb', True):
        return False
    features = way_features(w, node_lat, node_lon, node_elev)
    if not features:
        return False
    annotate_way_stats(features)
    p = features[0]['properties']
    if not meets_climb_minimum(p['wayDist'], p['wayAvgGrad'], all_steps(w)):
        return False
    write_climb_row(db, features, w, node_lat, node_lon)
    return True


def build_climbs_database(
    ways: Iterable[Way], node_lat: Floats, node_lon: Floats, node_elev: Floats, db_path: str | Path
) -> dict[str, int]:
    db_path = Path(db_path)
    print('Computing gradients …')
    with closing(open_climbs_db(db_path)) as climbs_db:
        climbs_written = sum(
            write_climb_if_qualifying(climbs_db, w, node_lat, node_lon, node_elev)
            for w in tqdm(ways, unit='way', desc='  Segments')
        )
        climbs_db.commit()

    db_size_mb = db_path.stat().st_size / 1e6
    print(f'    {climbs_written:,} climbs written to {db_path} ({db_size_mb:.1f} MB)')
    return {'hill_count': climbs_written}


# ── Commands ───────────────────────────────────────────────────────────────────


def print_next_steps(ways_path: Path) -> None:
    print('\n' + '─' * 60)
    print('Next steps (install tippecanoe: brew install tippecanoe):')
    print()
    print(f'  vertfinder-pipeline tiles --output-dir "{ways_path.parent}"')
    print(f'  tippecanoe -o "{ways_path.parent / "gradients.pmtiles"}" -Z10 -z16 --layer=gradients "{ways_path}"')
    print()
    print('Do not add --drop-*-as-needed: if a tile is too large, tippecanoe should fail')
    print('rather than silently leave gaps in climbs.')
    print('─' * 60)


def _check_output(output: Path, inputs: Sequence[Path], elevation_cache: Path) -> None:
    validate_output_paths(inputs, [output])
    if output.resolve().is_relative_to(elevation_cache.resolve()):
        raise ValueError(f'Output is inside elevation cache: {output}')


def run_process(
    osm_file: Path,
    output_dir: Path,
    *,
    elevation_source: str = DEFAULT_ELEVATION_SOURCE,
    elevation_cache: Path | None = None,
    bbox: Bounds | None = None,
    min_prominence: float = DEFAULT_MIN_PROMINENCE_M,
) -> dict[str, int]:
    from .dataset_metadata import write_metadata
    from .elevation_sources import default_cache

    elevation_cache = elevation_cache or default_cache(elevation_source)
    db_path = output_dir / OUT_CLIMBS_DB
    _check_output(db_path, [osm_file], elevation_cache)
    if not osm_file.is_file():
        raise ValueError(f'OSM file not found: {osm_file}')
    output_dir.mkdir(parents=True, exist_ok=True)

    ways, node_lat, node_lon = extract_ways(osm_file, bbox=bbox)
    ways = merge_connected_ways(ways)
    node_elev = lookup_elevations(node_lat, node_lon, source=elevation_source, cache_dir=elevation_cache)
    ways = split_ways_at_direction_changes(ways, node_elev, min_prominence_m=min_prominence)
    ways = trim_ways_to_climb_cores(ways, node_lat, node_lon, node_elev)
    partial = db_path.with_name(f'.{db_path.name}.partial')
    try:
        result = build_climbs_database(ways, node_lat, node_lon, node_elev, partial)
        write_metadata(partial, [elevation_source])
        partial.replace(db_path)
    finally:
        partial.unlink(missing_ok=True)
    print(f'    Wrote {db_path}')
    print_next_steps(output_dir / OUT_WAYS_GEOJSON)
    return result


def run_tiles(output_dir: Path) -> int:
    db_path = output_dir / OUT_CLIMBS_DB
    ways_path = output_dir / OUT_WAYS_GEOJSON
    validate_output_paths([db_path], [ways_path])
    if not db_path.is_file():
        raise ValueError(f'Database not found: {db_path}')
    print(f'Building {ways_path} from {db_path} …')
    count = build_way_tiles_geojson(db_path, ways_path)
    print(f'    {count:,} way features written to {ways_path}')
    print_next_steps(ways_path)
    return count
