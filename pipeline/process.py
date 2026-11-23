"""
Vertfinder climb processor
==========================
Finds running climbs in an OSM extract and writes them to climbs.db, then builds
per-way map tiles from that database.

    python -m pipeline --osm-file bristol-latest.osm.pbf --output-dir build
    python -m pipeline --output-dir build --tiles
    tippecanoe -o build/gradients.pmtiles -Z10 -z16 --layer=gradients build/gradients-ways.geojson

Elevation tiles are fetched on demand. Prefetch them for an area with
--download-elevation --bbox W S E N. Use scripts/build-regions.py for large areas.
"""

import sys, math, json, argparse, sqlite3, array
from pathlib import Path
from contextlib import closing

import numpy as np
from tqdm import tqdm

from .elevation_sources import download_copernicus_tiles, lookup_copernicus_elevations
from .way_chaining import chain_ways, slice_source_parts, source_properties
from .gap_model import gap_dist

try:
    import osmium
except ImportError:
    sys.exit("Missing dependency: pip install osmium")


# ── Config ─────────────────────────────────────────────────────────────────────

DEFAULT_ELEVATION_SOURCE = 'viewfinder'
OUT_CLIMBS_DB = Path('climbs.db')
OUT_WAYS_GEOJSON = Path('gradients-ways.geojson')

AVG_GRAD_BUCKET_M = 100

OVERVIEW_MIN_DIST_M = 500
OVERVIEW_MIN_GRAD   = 5.0
DETAIL_MINZOOM      = 14

HIGHWAY_TYPES = {
    'primary', 'secondary', 'tertiary', 'unclassified', 'residential',
    'living_street', 'service', 'road', 'path', 'track',
    'cycleway', 'bridleway', 'footway', 'steps',
}

CLIMB_MIN_DIST_M = 200
CLIMB_MIN_GRAD   = 5.0
STEPS_MIN_GAIN_M = 20
CLIMB_CORE_MIN_GRAD = 3.0

NO_ACCESS         = {'private', 'no', 'customers', 'emergency', 'delivery', 'military', 'agricultural', 'forestry', 'permit'}
FOOT_ALLOWED      = {'yes', 'designated', 'permissive'}
EXCLUDED_SERVICE  = {'parking_aisle', 'driveway', 'drive-through'}
EXCLUDED_FOOTWAY  = {'crossing', 'traffic_island', 'link', 'access_aisle'}
PAVEMENT_PRESENT  = {'both', 'left', 'right', 'yes', 'separate'}
SIDEWALK_KEYS     = ('sidewalk', 'sidewalk:both', 'sidewalk:left', 'sidewalk:right')
EXCLUDED_SAC_SCALES = {
    'demanding_mountain_hiking', 'alpine_hiking',
    'demanding_alpine_hiking', 'difficult_alpine_hiking',
}
SOURCE_TAG_KEYS = {
    'highway', 'name', 'surface', 'access', 'foot', 'sac_scale',
    'bridge', 'tunnel', 'layer', 'oneway',
}
SOURCE_TAG_PREFIXES = ('access:', 'foot:', 'oneway:')


# ── Helpers ────────────────────────────────────────────────────────────────────

def is_runnable_way(tags):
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


def highway_of(tags):
    if tags.get('highway') == 'footway' and tags.get('footway') == 'sidewalk':
        return 'sidewalk'
    return tags.get('highway')


def has_pavement(tags):
    return highway_of(tags) == 'sidewalk' or any(tags.get(k) in PAVEMENT_PRESENT for k in SIDEWALK_KEYS)


def has_steps(w):
    return w['highway'] == 'steps' or any(part['tags'].get('highway') == 'steps' for part in w.get('source_parts', ()))


def all_steps(w):
    return w['highway'] == 'steps' and all(part['tags'].get('highway') == 'steps' for part in w.get('source_parts', ()))


def meets_climb_minimum(dist_m, avg_grad, steps_only=False):
    if steps_only:
        return avg_grad >= CLIMB_MIN_GRAD and dist_m * avg_grad / 100 >= STEPS_MIN_GAIN_M
    return dist_m >= CLIMB_MIN_DIST_M and avg_grad >= CLIMB_MIN_GRAD


def _validate_output_paths(inputs, outputs):
    inputs = [Path(path) for path in inputs]
    outputs = [Path(path) for path in outputs]
    for index, output in enumerate(outputs):
        for other in inputs + outputs[:index]:
            if (output.resolve() == other.resolve()
                    or output.exists() and other.exists() and output.samefile(other)):
                raise ValueError(f'Output aliases an input or another output: {output}')


def haversine(lat1, lon1, lat2, lon2):
    R = 6_371_000
    f1, f2 = math.radians(lat1), math.radians(lat2)
    df = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(df / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def gradient_color(pct):
    a = abs(pct)
    if a < 3:  return '#2d9c5a'
    if a < 6:  return '#e0a800'
    if a < 10: return '#e8590c'
    if a < 15: return '#c1121f'
    return '#6a1b9a'


# ── Elevation tiles ────────────────────────────────────────────────────────────

def download_elevation(bounds, source=DEFAULT_ELEVATION_SOURCE, cache_dir=None):
    from .elevation_sources import default_cache
    cache_dir = cache_dir if cache_dir is not None else default_cache(source)
    if source == 'viewfinder':
        from .viewfinder import download_viewfinder_tiles
        return download_viewfinder_tiles(bounds, cache_dir)
    if source == 'copernicus':
        return download_copernicus_tiles(bounds, cache_dir)
    raise ValueError(f'Unknown elevation source: {source}')


def lookup_elevations(node_lat, node_lon, source=None, cache_dir=None):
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
    def __init__(self, bbox=None):
        super().__init__()
        self.ways  = []
        self.bbox  = bbox   # (S, W, N, E) or None for whole file
        self._seen = 0

    def way(self, w):
        hw = w.tags.get('highway')
        if hw not in HIGHWAY_TYPES or not is_runnable_way(w.tags):
            return
        nodes = []
        ranges = []
        last_ordinal = None
        run_start = run_source_start = 0
        for ordinal, n in enumerate(w.nodes):
            if not n.location.valid():
                continue
            lat, lon = n.location.lat, n.location.lon
            if self.bbox:
                S, W, N, E = self.bbox
                if not (S <= lat <= N and W <= lon <= E):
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
        if len(nodes) < 2:
            return
        if len(nodes) - 1 > run_start:
            ranges.append((run_start, len(nodes) - 1, run_source_start, last_ordinal))
        source_tags = {key: value for key, value in dict(w.tags).items()
                       if key in SOURCE_TAG_KEYS or key.startswith(SOURCE_TAG_PREFIXES)}
        source_tags['highway'] = highway_of(w.tags)
        pavement = has_pavement(w.tags)
        self.ways.append({
            'id':      w.id,
            'name':    w.tags.get('name', ''),
            'highway': source_tags['highway'],
            'nodes':   nodes,
            'pavement': pavement,
            'source_parts': [
                {'way_id': w.id, 'start': start, 'end': end, 'source_start': source_start,
                 'source_end': source_end, 'reversed': False, 'tags': source_tags, 'pavement': pavement}
                for start, end, source_start, source_end in ranges],
        })
        self._seen += 1
        if self._seen % 100_000 == 0:
            print(f'    {self._seen:,} ways read…', end='\r', flush=True)


def extract_ways(osm_file, bbox=None):
    osm_file = Path(osm_file)
    print(f'Parsing {osm_file} …')
    if bbox:
        print(f'      Filtering to bbox {bbox}')
    if not osm_file.exists():
        sys.exit(f'OSM file not found: {osm_file}')
    handler = WayHandler(bbox=bbox)
    for idx in ('flex_mem', 'sparse_mem_array', 'dense_file_array,nodes.idx'):
        try:
            handler.apply_file(str(osm_file), locations=True, idx=idx)
            break
        except Exception as e:
            last_err = e
            handler.ways = []
    else:
        sys.exit(f'Failed to parse OSM file: {last_err}')

    total_occurrences = sum(len(w['nodes']) for w in handler.ways)
    print(f'\n    {len(handler.ways):,} highway ways | {total_occurrences:,} node references')
    print('    Flattening and deduplicating nodes …')

    all_refs = array.array('q')  # OSM node ids (int64 — exceed uint32 range)
    all_lats = array.array('d')
    all_lons = array.array('d')
    for w in handler.ways:
        start = len(all_refs)
        for ref, lat, lon in w['nodes']:
            all_refs.append(ref)
            all_lats.append(lat)
            all_lons.append(lon)
        w['span'] = (start, len(all_refs))
        del w['nodes']

    refs = np.frombuffer(all_refs, dtype=np.int64)
    unique_refs, first_idx, inverse = np.unique(refs, return_index=True, return_inverse=True)
    lats_all = np.frombuffer(all_lats, dtype=np.float64)
    lons_all = np.frombuffer(all_lons, dtype=np.float64)
    node_lat = lats_all[first_idx]
    node_lon = lons_all[first_idx]

    for w in handler.ways:
        start, end = w.pop('span')
        w['nodes'] = array.array('I', inverse[start:end])

    print(f'    {len(unique_refs):,} unique nodes')
    return handler.ways, node_lat, node_lon


# ── Chain connected ways ───────────────────────────────────────────────────────

def merge_connected_ways(ways):
    result = chain_ways(ways)
    print(f'    {len(result):,} ways after chaining ({len(ways):,} input ways)')
    return result


# ── Split ways at elevation direction changes ──────────────────────────────────

def split_ways_at_direction_changes(ways, node_elev, min_prominence_m=5.0, *, quiet=False):
    """Split ways at local elevation extrema with sufficient prominence.

    A road that climbs then descends (or vice versa) becomes two separate ways,
    each with its own wayId, wayDist, and wayAvgGrad in the tile data.

    min_prominence_m: a direction reversal must exceed this many metres of
    elevation change before being treated as a genuine new climb/descent.
    Too small → spurious splits on elevation noise; too large → misses real reversals.
    """

    def find_split_node_indices(nodes):
        valid = []
        for i, n in enumerate(nodes):
            e = node_elev[n]
            if not math.isnan(e):
                valid.append((i, float(e)))

        if len(valid) < 4:
            return []

        split_idxs = []
        last_ext_vi   = 0
        last_ext_elev = valid[0][1]
        direction     = 0  # 0=unknown, 1=ascending, -1=descending

        for vi in range(1, len(valid)):
            curr_elev = valid[vi][1]

            if direction == 0:
                if curr_elev - last_ext_elev >= min_prominence_m:
                    direction     = 1
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev
                elif last_ext_elev - curr_elev >= min_prominence_m:
                    direction     = -1
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev

            elif direction == 1:  # ascending — track the peak
                if curr_elev >= last_ext_elev:
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev
                elif last_ext_elev - curr_elev >= min_prominence_m:
                    split_idxs.append(valid[last_ext_vi][0])
                    direction     = -1
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev

            else:  # descending — track the valley
                if curr_elev <= last_ext_elev:
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev
                elif curr_elev - last_ext_elev >= min_prominence_m:
                    split_idxs.append(valid[last_ext_vi][0])
                    direction     = 1
                    last_ext_vi   = vi
                    last_ext_elev = curr_elev

        return split_idxs

    result      = []
    split_count = 0

    for w in ways:
        nodes      = w['nodes']
        split_idxs = find_split_node_indices(nodes)

        if not split_idxs:
            result.append(w)
            continue

        # The extremum node is shared: end of one sub-way, start of the next.
        boundaries = [0] + split_idxs + [len(nodes) - 1]
        sub_ways   = [
            _sub_way(w, f"{w['id']}_{i}", boundaries[i], boundaries[i + 1])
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


def _sub_way(w, way_id, start, end):
    child = {
        'id':      way_id,
        'name':    w['name'],
        'highway': w['highway'],
        'nodes':   w['nodes'][start:end + 1],
        'pavement': w['pavement'],
    }
    if 'source_parts' in w:
        child['source_parts'] = slice_source_parts(w['source_parts'], start, end)
        if child['source_parts']:
            child.update(source_properties(child['source_parts']))
    return child


# ── Trim ways to their steep cores ─────────────────────────────────────────────

def _way_segments(w, node_lat, node_lon, node_elev):
    """Storage's segments of a way as (end node index, gradient × distance, distance)."""
    segments, end = [], 0
    for f in _way_features(w, node_lat, node_lon, node_elev):
        coords = f['geometry']['coordinates']
        end += len(coords) - 1
        dist = _segment_dist(coords)
        segments.append((end, f['properties']['gradient'] * dist, dist))
    return segments


def trim_ways_to_climb_cores(ways, node_lat, node_lon, node_elev, min_grad=CLIMB_CORE_MIN_GRAD, *, quiet=False):
    from .climb_cores import trim_ways
    return trim_ways(ways, node_lat, node_lon, node_elev, min_grad, quiet=quiet)


# ── Segment features ───────────────────────────────────────────────────────────

def _make_feature(coords, grad, w):
    return {
        'type': 'Feature',
        'geometry': { 'type': 'LineString', 'coordinates': coords },
        'properties': {
            'gradient':    grad,
            'highway':     w['highway'],
            'name':        w['name'],
            'wayId':       w['id'],
            # Placeholders — filled in by _annotate_way_stats after all segments built
            'wayDist':     0.0,
            'wayAvgGrad':  0.0,
            'wayGapDist':  0.0,
        },
    }


def _segment_dist(coords):
    c1, c2 = coords[0], coords[-1]
    return haversine(c1[1], c1[0], c2[1], c2[0])


def _bucketed_avg_grad(grad_dists, window=AVG_GRAD_BUCKET_M):
    # Signed gradients are averaged within each bucket first so short-segment elevation noise cancels.
    total = sum(d for _, d in grad_dists)
    if total <= 0:
        return 0.0
    ordered = grad_dists if sum(g * d for g, d in grad_dists) >= 0 else list(reversed(grad_dists))
    acc = bucket_grad_dist = bucket_dist = 0.0
    for i, (grad, dist) in enumerate(ordered):
        bucket_grad_dist += grad * dist
        bucket_dist      += dist
        if bucket_dist >= window or i == len(ordered) - 1:
            acc += abs(bucket_grad_dist)
            bucket_grad_dist = bucket_dist = 0.0
    return acc / total


def _annotate_way_stats(features):
    """Compute per-way totals across ALL segments and write them back onto each feature."""
    by_way = {}
    for f in features:
        grad_dist = (f['properties']['gradient'], _segment_dist(f['geometry']['coordinates']))
        by_way.setdefault(f['properties']['wayId'], []).append(grad_dist)
    stats = {
        wid: (round(sum(d for _, d in gd), 1), round(_bucketed_avg_grad(gd), 2), round(gap_dist(gd), 1))
        for wid, gd in by_way.items()
    }
    for f in features:
        p = f['properties']
        p['wayDist'], p['wayAvgGrad'], p['wayGapDist'] = stats[p['wayId']]


# ── Climbs database ────────────────────────────────────────────────────────────

def _way_midpoint(nodes, node_lat, node_lon):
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


def open_climbs_db(path=OUT_CLIMBS_DB):
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.execute('''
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
    ''')
    db.execute('CREATE INDEX idx_climbs_filter ON climbs(dist_m, avg_grad)')
    db.execute('CREATE VIRTUAL TABLE climbs_rtree USING rtree(id, min_lat, max_lat, min_lon, max_lon)')
    db.execute('''
        CREATE TABLE way_geometry (
            way_id   TEXT PRIMARY KEY,
            geometry TEXT NOT NULL
        )
    ''')
    return db


def write_climb_row(db, features, w, node_lat, node_lon):
    """One summary row, search index entry and segment geometry per climb."""
    p = features[0]['properties']
    lat, lon = _way_midpoint(w['nodes'], node_lat, node_lon)
    cur = db.execute(
        'INSERT INTO climbs (way_id, name, highway, dist_m, avg_grad, pavement, lat, lon, gap_dist_m, has_steps)'
        ' VALUES (?,?,?,?,?,?,?,?,?,?)',
        (p['wayId'], p['name'], p['highway'], p['wayDist'], p['wayAvgGrad'], int(w['pavement']), float(lat), float(lon),
         p['wayGapDist'], int(has_steps(w)))
    )
    db.execute(
        'INSERT INTO climbs_rtree (id, min_lat, max_lat, min_lon, max_lon) VALUES (?,?,?,?,?)',
        (cur.lastrowid, float(lat), float(lat), float(lon), float(lon))
    )
    geometry = json.dumps([
        {'coords': f['geometry']['coordinates'], 'gradient': f['properties']['gradient']}
        for f in features
    ])
    db.execute('INSERT INTO way_geometry (way_id, geometry) VALUES (?, ?)', (p['wayId'], geometry))


# ── Way tiles (one feature per way, from climbs.db) ─────────────────────────────

def _way_lines(segments):
    lines = []
    for seg in segments:
        coords = seg['coords']
        if lines and lines[-1][-1] == coords[0]:
            lines[-1].extend(coords[1:])
        else:
            lines.append(list(coords))
    return lines


def _tile_way_id(way_id):
    return int(way_id) if way_id.isdigit() else way_id


def way_tile_features(way_id, highway, dist_m, avg_grad, pavement, steps, segments, gap_dist_m):
    properties = {
        'wayId':      _tile_way_id(way_id),
        'highway':    highway,
        'wayDist':    dist_m,
        'wayAvgGrad': avg_grad,
        'wayGapDist': gap_dist_m,
        'colorAvg':   gradient_color(avg_grad),
        'pavement':   bool(pavement),
        'steps':      bool(steps),
    }
    in_overview = dist_m >= OVERVIEW_MIN_DIST_M and avg_grad >= OVERVIEW_MIN_GRAD
    features = []
    for line in _way_lines(segments):
        feature = {
            'type': 'Feature',
            'geometry': {'type': 'LineString', 'coordinates': line},
            'properties': properties,
        }
        if not in_overview:
            feature['tippecanoe'] = {'minzoom': DETAIL_MINZOOM}
        features.append(feature)
    return features


def build_way_tiles_geojson(db_path=OUT_CLIMBS_DB, out_path=OUT_WAYS_GEOJSON):
    _validate_output_paths([db_path], [out_path])
    db = sqlite3.connect(db_path)
    rows = db.execute('''
        SELECT c.way_id, c.highway, c.dist_m, c.avg_grad, c.pavement, c.has_steps, c.gap_dist_m, g.geometry
        FROM climbs c JOIN way_geometry g ON g.way_id = c.way_id
    ''')
    written = 0
    with open(out_path, 'w') as out:
        out.write('{"type":"FeatureCollection","features":[')
        for way_id, highway, dist_m, avg_grad, pavement, steps, gap_dist_m, geometry in tqdm(rows, unit='way', desc='  Ways'):
            for feature in way_tile_features(way_id, highway, dist_m, avg_grad, pavement, steps, json.loads(geometry),
                                             gap_dist_m):
                if written:
                    out.write(',')
                out.write(json.dumps(feature, separators=(',', ':')))
                written += 1
        out.write(']}')
    db.close()
    return written


def _way_features(w, node_lat, node_lon, node_elev):
    """Segment features for a way, one per node pair; pairs without a gradient extend their neighbour."""
    nodes = w['nodes']
    coords_ll = [(node_lat[i], node_lon[i]) for i in nodes]
    elevs     = [float(node_elev[i]) for i in nodes]
    features = []
    pending = []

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


def build_climbs_database(ways, node_lat, node_lon, node_elev, db_path):
    db_path = Path(db_path)
    print('Computing gradients …')
    climbs_written = 0
    with closing(open_climbs_db(db_path)) as climbs_db:
        for w in tqdm(ways, unit='way', desc='  Segments'):
            if not w.get('climb', True):
                continue
            features = _way_features(w, node_lat, node_lon, node_elev)
            if not features:
                continue
            _annotate_way_stats(features)
            p = features[0]['properties']
            if meets_climb_minimum(p['wayDist'], p['wayAvgGrad'], all_steps(w)):
                write_climb_row(climbs_db, features, w, node_lat, node_lon)
                climbs_written += 1
        climbs_db.commit()

    db_size_mb = db_path.stat().st_size / 1e6
    print(f'    {climbs_written:,} climbs written to {db_path} ({db_size_mb:.1f} MB)')
    return {'hill_count': climbs_written}


# ── CLI ────────────────────────────────────────────────────────────────────────

def print_next_steps(ways_path):
    print('\n' + '─' * 60)
    print('Next steps (install tippecanoe: brew install tippecanoe):')
    print()
    print(f'  python -m pipeline --output-dir "{ways_path.parent}" --tiles')
    print(f'  tippecanoe -o "{ways_path.parent / "gradients.pmtiles"}" -Z10 -z16 --layer=gradients "{ways_path}"')
    print()
    print('Do not add --drop-*-as-needed: if a tile is too large, tippecanoe should fail')
    print('rather than silently leave gaps in climbs.')
    print('─' * 60)


def build_parser():
    ap = argparse.ArgumentParser(prog='python -m pipeline', description='Vertfinder climb processor')
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--osm-file', type=Path, help='OSM extract to find climbs in')
    mode.add_argument('--tiles', action='store_true',
                      help=f'Build {OUT_WAYS_GEOJSON} (one feature per way) from {OUT_CLIMBS_DB} for tippecanoe and exit')
    mode.add_argument('--download-elevation', action='store_true',
                      help='Prefetch elevation tiles for --bbox and exit')
    ap.add_argument('--output-dir', type=Path, default=Path('.'), help='Directory for climbs.db and the tile GeoJSON')
    ap.add_argument('--elevation-source', choices=('viewfinder', 'copernicus'), default=DEFAULT_ELEVATION_SOURCE,
                    help='Elevation source (default: Viewfinder Panoramas 1 arcsecond, bilinear)')
    ap.add_argument('--elevation-cache', type=Path, default=None, metavar='PATH',
                    help='Tile cache (default: viewfinder_tiles or copernicus_tiles)')
    ap.add_argument('--bbox', type=float, nargs=4, metavar=('W', 'S', 'E', 'N'),
                    help='Restrict to bounding box, e.g: --bbox -2.7 51.3 -2.4 51.6')
    ap.add_argument('--min-prominence', type=float, default=5.0, metavar='M',
                    help='Minimum elevation change in metres to treat a gradient reversal as a new climb/descent (default: 5.0)')
    return ap


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    from .elevation_sources import default_cache
    args.elevation_cache = args.elevation_cache or default_cache(args.elevation_source)
    db_path = args.output_dir / OUT_CLIMBS_DB
    ways_path = args.output_dir / OUT_WAYS_GEOJSON

    if args.download_elevation:
        if not args.bbox:
            parser.error('--download-elevation requires --bbox')
        download_elevation(args.bbox, source=args.elevation_source, cache_dir=args.elevation_cache)
        return

    output = ways_path if args.tiles else db_path
    _validate_output_paths([db_path] if args.tiles else [args.osm_file], [output])
    if output.resolve().is_relative_to(args.elevation_cache.resolve()):
        raise ValueError(f'Output is inside elevation cache: {output}')

    if args.tiles:
        if not db_path.is_file():
            raise ValueError(f'Database not found: {db_path}')
        print(f'Building {ways_path} from {db_path} …')
        count = build_way_tiles_geojson(db_path, ways_path)
        print(f'    {count:,} way features written to {ways_path}')
        print_next_steps(ways_path)
        return

    if not args.osm_file.is_file():
        raise ValueError(f'OSM file not found: {args.osm_file}')
    bbox = None
    if args.bbox:
        w, s, e, n = args.bbox
        bbox = (s, w, n, e)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    ways, node_lat, node_lon = extract_ways(args.osm_file, bbox=bbox)
    ways      = merge_connected_ways(ways)
    node_elev = lookup_elevations(node_lat, node_lon, source=args.elevation_source, cache_dir=args.elevation_cache)
    ways      = split_ways_at_direction_changes(ways, node_elev, min_prominence_m=args.min_prominence)
    ways      = trim_ways_to_climb_cores(ways, node_lat, node_lon, node_elev)
    build_climbs_database(ways, node_lat, node_lon, node_elev, db_path)
    from .dataset_metadata import write_metadata
    write_metadata(db_path, [args.elevation_source])
    print_next_steps(ways_path)


if __name__ == '__main__':
    main()