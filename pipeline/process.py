#!/usr/bin/env python3
"""
Vertfinder - Batch gradient pre-processor
==========================================
Produces a GeoJSON of gradient-annotated road segments for the whole of Great Britain.
Then build per-way map tiles from climbs.db with --tiles and tippecanoe (see below).

Setup
-----
    pip install osmium rasterio numpy requests tqdm elevation shapely

    # Optionally prefetch Viewfinder 1 arcsecond tiles (also fetched on demand):
    python -m pipeline --download-elevation

    # Then run the full pipeline:
    python -m pipeline

    # Test on a small bbox first (much faster):
    python -m pipeline --bbox -2.7,51.3,-2.4,51.6

Final steps (requires tippecanoe: brew install tippecanoe)
----------------------------------------------------------
    # One feature per way from climbs.db; ways under 500 m or 5% only appear from z14
    python -m pipeline --tiles

    # No --drop-*-as-needed: an oversized tile should fail the build, not leave gaps
    tippecanoe -o gradients.pmtiles -Z10 -z16 --layer=gradients gradients-ways.geojson
"""

import os, sys, math, json, argparse, sqlite3, array
from pathlib import Path
from contextlib import closing, nullcontext

import numpy as np
import requests
from tqdm import tqdm

from .elevation_sources import (
    COPERNICUS_CACHE_DIR, download_copernicus_tiles, lookup_copernicus_elevations,
)
from .way_chaining import chain_ways, slice_source_parts, source_properties
from .gap_model import gap_dist

try:
    import osmium
except ImportError:
    sys.exit("Missing dependency: pip install osmium")

try:
    import rasterio
    import rasterio.transform
except ImportError:
    sys.exit("Missing dependency: pip install rasterio")


# ── Config ─────────────────────────────────────────────────────────────────────

#OSM_URL      = 'https://download.geofabrik.de/europe/united-kingdom/england/bristol-latest.osm.pbf'
OSM_URL      = 'https://download.geofabrik.de/europe/united-kingdom-260618.osm.pbf'
OSM_FILE     = Path('united-kingdom-260618.osm.pbf')
ELEV_FILE    = Path('srtm_uk.tif')
DEFAULT_ELEVATION_SOURCE = 'viewfinder'
OUT_GEOJSON  = Path('gradients.geojson')
OUT_CLIMBS_DB = Path('climbs.db')
OUT_WAYS_GEOJSON = Path('gradients-ways.geojson')

AVG_GRAD_BUCKET_M = 100

OVERVIEW_MIN_DIST_M = 500
OVERVIEW_MIN_GRAD   = 5.0
DETAIL_MINZOOM      = 14

# UK bounding box for elevation download
ELEV_BOUNDS  = (-8, 49, 2, 61)  # west, south, east, north

HIGHWAY_TYPES = {
    'primary', 'secondary', 'tertiary', 'unclassified', 'residential',
    'living_street', 'service', 'road', 'path', 'track',
    'cycleway', 'bridleway', 'footway', 'steps',
}

MIN_SEGMENT_M      = 0
GRADIENT_THRESHOLD = 0.0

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


# ── Step 1: Download OSM PBF ───────────────────────────────────────────────────

def download_osm():
    if OSM_FILE.exists():
        size_gb = OSM_FILE.stat().st_size / 1e9
        print(f'[1/4] OSM file already present: {OSM_FILE} ({size_gb:.1f} GB)')
        return

    print(f'[1/4] Downloading {OSM_URL} …')
    r = requests.get(OSM_URL, stream=True, timeout=60,
                     headers={'User-Agent': 'Vertfinder/1.0'})
    r.raise_for_status()
    content_type = r.headers.get('content-type', '')
    if 'html' in content_type:
        sys.exit(f'Download returned HTML instead of a PBF file — check the URL:\n  {OSM_URL}')
    total = int(r.headers.get('content-length', 0))
    tmp = OSM_FILE.with_suffix('.tmp')
    with open(tmp, 'wb') as f, tqdm(total=total or None, unit='B', unit_scale=True, desc='  OSM') as bar:
        for chunk in r.iter_content(chunk_size=1 << 20):
            f.write(chunk)
            bar.update(len(chunk))
    size_mb = tmp.stat().st_size / 1e6
    if size_mb < 1:
        tmp.unlink()
        sys.exit(f'Download too small ({size_mb:.2f} MB) — likely an error page. Check:\n  {OSM_URL}')
    tmp.rename(OSM_FILE)
    print(f'    Saved {OSM_FILE} ({size_mb:.0f} MB)')


# ── Legacy Skadi elevation raster ─────────────────────────────────────────────
# Explicit Skadi uses AWS public terrain tiles (SRTM1, 30m).
# Tiles are 1°×1° HGT files hosted at s3.amazonaws.com/elevation-tiles-prod/skadi/
# Ocean/missing tiles return 404 and are silently skipped.

TILES_DIR = Path('srtm_tiles')
AWS_BASE  = 'https://s3.amazonaws.com/elevation-tiles-prod/skadi'


def _hgt_stem(lat, lon):
    """Return tile filename stem, e.g. N51W002"""
    lat_s = f"N{lat:02d}"  if lat >= 0 else f"S{-lat:02d}"
    lon_s = f"E{lon:03d}" if lon >= 0 else f"W{-lon:03d}"
    return f"{lat_s}{lon_s}"


def download_elevation(source=DEFAULT_ELEVATION_SOURCE, cache_dir=None):
    from .elevation_sources import default_cache
    cache_dir = cache_dir if cache_dir is not None else default_cache(source)
    if source == 'viewfinder':
        from .viewfinder import download_viewfinder_tiles
        return download_viewfinder_tiles(ELEV_BOUNDS, cache_dir)
    if source == 'copernicus':
        return download_copernicus_tiles(ELEV_BOUNDS, cache_dir)
    if source == 'skadi':
        print('[elev] Skadi SRTM1 (legacy raster)')
        return _download_skadi_elevation()
    raise ValueError(f'Unknown elevation source: {source}')


def _download_skadi_elevation():
    import gzip, shutil
    from rasterio.merge import merge as rio_merge

    if ELEV_FILE.exists():
        size_mb = ELEV_FILE.stat().st_size / 1e6
        print(f'[elev] Elevation file already present: {ELEV_FILE} ({size_mb:.0f} MB)')
        return

    TILES_DIR.mkdir(exist_ok=True)
    W, S, E, N = ELEV_BOUNDS

    lats = range(int(math.floor(S)), int(math.ceil(N)))
    lons = range(int(math.floor(W)), int(math.ceil(E)))
    total_tiles = len(lats) * len(lons)
    print(f'[elev] Downloading SRTM1 (30m) tiles for UK — up to {total_tiles} tiles from AWS …')
    print(f'       Ocean tiles return 404 and are skipped. Expect ~60–70 land tiles.')

    hgt_files = []
    with tqdm(total=total_tiles, unit='tile') as bar:
        for lat in lats:
            lat_dir = f"N{lat:02d}" if lat >= 0 else f"S{-lat:02d}"
            for lon in lons:
                stem     = _hgt_stem(lat, lon)
                hgt_path = TILES_DIR / f"{stem}.hgt"
                bar.set_description(stem)

                if hgt_path.exists():
                    hgt_files.append(hgt_path)
                    bar.update(1)
                    continue

                url = f"{AWS_BASE}/{lat_dir}/{stem}.hgt.gz"
                try:
                    r = requests.get(url, timeout=30)
                    if r.status_code == 404:
                        bar.update(1)
                        continue  # ocean or no-data tile
                    r.raise_for_status()
                    gz_path = TILES_DIR / f"{stem}.hgt.gz"
                    gz_path.write_bytes(r.content)
                    with gzip.open(gz_path, 'rb') as fin, open(hgt_path, 'wb') as fout:
                        shutil.copyfileobj(fin, fout)
                    gz_path.unlink()
                    hgt_files.append(hgt_path)
                except Exception as e:
                    tqdm.write(f'    Warning: {stem} — {e}')
                bar.update(1)

    if not hgt_files:
        sys.exit('No elevation tiles downloaded — check network and bounds.')

    print(f'    Downloaded {len(hgt_files)} tiles. Merging into {ELEV_FILE} …')
    datasets = [rasterio.open(f) for f in hgt_files]
    mosaic, transform = rio_merge(datasets)

    profile = datasets[0].profile.copy()
    profile.update({
        'driver':    'GTiff',
        'height':    mosaic.shape[1],
        'width':     mosaic.shape[2],
        'transform': transform,
        'compress':  'lzw',
    })
    with rasterio.open(ELEV_FILE, 'w', **profile) as dst:
        dst.write(mosaic)
    for ds in datasets:
        ds.close()

    size_mb = ELEV_FILE.stat().st_size / 1e6
    print(f'    Saved {ELEV_FILE} ({size_mb:.0f} MB)')


# ── Step 3: Parse OSM ways ─────────────────────────────────────────────────────

class WayHandler(osmium.SimpleHandler):
    """Collects way metadata plus each way's raw (OSM node id, lat, lon) list.

    The per-way list here deliberately mirrors the old plain list-of-node-values shape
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


def extract_ways(bbox=None, osm_file=None):
    osm_file = Path(osm_file) if osm_file is not None else OSM_FILE
    print(f'[2/4] Parsing {osm_file} …')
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


# ── Step 3b: Chain same-named connected ways ───────────────────────────────────

def merge_connected_ways(ways):
    result = chain_ways(ways)
    print(f'    {len(result):,} ways after chaining ({len(ways):,} input ways)')
    return result


# ── Step 3c: Split ways at elevation direction changes ─────────────────────────

def split_ways_at_direction_changes(ways, node_elev, min_prominence_m=5.0, *, quiet=False):
    """Split ways at local elevation extrema with sufficient prominence.

    A road that climbs then descends (or vice versa) becomes two separate ways,
    each with its own wayId, wayDist, and wayAvgGrad in the tile data.

    min_prominence_m: a direction reversal must exceed this many metres of
    elevation change before being treated as a genuine new climb/descent.
    Too small → spurious splits on SRTM noise; too large → misses real reversals.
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


# ── Step 3d: Trim ways to their steep cores ────────────────────────────────────

def _way_segments(w, node_lat, node_lon, node_elev, min_segment_m):
    """Storage's segments of a way as (end node index, gradient × distance, distance)."""
    segments, end = [], 0
    for f in _way_features(w, node_lat, node_lon, node_elev, min_segment_m):
        coords = f['geometry']['coordinates']
        end += len(coords) - 1
        dist = _segment_dist(coords)
        segments.append((end, f['properties']['gradient'] * dist, dist))
    return segments


def trim_ways_to_climb_cores(ways, node_lat, node_lon, node_elev, min_grad=CLIMB_CORE_MIN_GRAD, min_segment_m=None, *, quiet=False):
    from .climb_cores import trim_ways
    return trim_ways(ways, node_lat, node_lon, node_elev, min_grad, min_segment_m, quiet=quiet)


# ── Step 4: Vectorised elevation lookup ────────────────────────────────────────

def lookup_elevations(node_lat, node_lon, source=None, cache_dir=None, elevation_raster=None):
    source = source or DEFAULT_ELEVATION_SOURCE
    from .elevation_sources import default_cache, make_sampler
    cache_dir = cache_dir if cache_dir is not None else default_cache(source)
    if source == 'viewfinder':
        print(f'[elev] Viewfinder Panoramas 1 arcsecond; bilinear sampling; cache: {cache_dir}')
        return make_sampler(source, cache_dir).sample(node_lat, node_lon)
    if source == 'copernicus':
        return lookup_copernicus_elevations(node_lat, node_lon, cache_dir)
    if source == 'skadi':
        return _lookup_skadi_elevations(node_lat, node_lon, elevation_raster)
    raise ValueError(f'Unknown elevation source: {source}')


def _lookup_skadi_elevations(node_lat, node_lon, elevation_raster=None):
    elevation_raster = Path(elevation_raster) if elevation_raster is not None else ELEV_FILE
    print(f'[3/4] Looking up Skadi SRTM1 elevations from {elevation_raster} …')
    if not elevation_raster.exists():
        sys.exit(
            f'\nElevation file not found: {elevation_raster}\n'
            f'Run:  python -m pipeline --download-elevation --elevation-source skadi'
        )

    n = len(node_lat)
    print(f'    {n:,} unique nodes to look up')

    with rasterio.open(elevation_raster) as src:
        nodata = src.nodata if src.nodata is not None else -32768

        # Convert geographic coords → pixel row/col
        rows, cols = rasterio.transform.rowcol(src.transform, node_lon, node_lat)
        rows = np.clip(rows, 0, src.height - 1).astype(np.intp)
        cols = np.clip(cols, 0, src.width  - 1).astype(np.intp)

        # Load band into memory (SRTM3 for UK is ~350 MB as int16)
        print(f'    Loading raster ({src.width}×{src.height} pixels) …')
        band = src.read(1)

    elevs = band[rows, cols].astype(np.float32)
    elevs[elevs == nodata] = np.nan

    valid = int(np.sum(~np.isnan(elevs)))
    print(f'    {valid:,} / {n:,} nodes have valid elevation ({100*valid/n:.1f}%)')

    return elevs


# ── Step 5: Build GeoJSON ──────────────────────────────────────────────────────

def _make_feature(coords, grad, w):
    return {
        'type': 'Feature',
        'geometry': { 'type': 'LineString', 'coordinates': coords },
        'properties': {
            'gradient':    grad,
            'color':       gradient_color(grad),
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


# ── Climbs DB (national search index) ───────────────────────────────────────────

def _way_midpoint(nodes, node_lat, node_lon):
    """Cumulative-distance midpoint of a way's node list — mirrors getPointAtDistance in src/utils.js."""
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
    """One summary row per way — the national-search counterpart to the per-segment tile features."""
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


def recompute_avg_grads(db_path=OUT_CLIMBS_DB):
    """Rewrite climbs.avg_grad from the stored segment gradients (for databases built before bucketing)."""
    db = sqlite3.connect(db_path)
    updated = 0

    def updates():
        nonlocal updated
        for way_id, geometry in tqdm(db.execute('SELECT way_id, geometry FROM way_geometry'), unit='way', desc='  Ways'):
            grad_dists = [(s['gradient'], _segment_dist(s['coords'])) for s in json.loads(geometry)]
            updated += 1
            yield round(_bucketed_avg_grad(grad_dists), 2), way_id

    db.executemany('UPDATE climbs SET avg_grad = ? WHERE way_id = ?', updates())
    db.commit()
    db.close()
    return updated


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


def _annotate_bucket_colors(features):
    """Pre-compute bucketed gradient colours for fixed window sizes.

    For each way, segments are walked in emission order (sequential along the
    road).  Segments are accumulated into sequential fixed-distance buckets
    (same algorithm as the JS bucketedOverlayGeoJSON), and each segment is
    tagged with the average-gradient colour of the bucket it falls in.

    Properties written: color50, color100, color150, color200, colorAvg.
    colorAvg reuses the already-computed wayAvgGrad.
    """
    from collections import defaultdict

    by_way = defaultdict(list)
    for f in features:
        by_way[f['properties']['wayId']].append(f)

    for way_feats in by_way.values():
        dists = []
        for f in way_feats:
            coords = f['geometry']['coordinates']
            c1, c2 = coords[0], coords[-1]
            dists.append(haversine(c1[1], c1[0], c2[1], c2[0]))

        # Orient bucketing from the downhill end so color100 etc. match the JS
        # ascent view (which always buckets from lowest elevation upward).
        net_elev = sum(f['properties']['gradient'] * d / 100
                       for f, d in zip(way_feats, dists))
        if net_elev < 0:
            work_feats = list(reversed(way_feats))
            work_dists = list(reversed(dists))
            n = len(way_feats)
            index_map = lambda i, n=n: n - 1 - i
        else:
            work_feats = way_feats
            work_dists = dists
            index_map = lambda i: i

        for window in (50, 100, 150, 200):
            prop = f'color{window}'
            bucket_grad_dist = 0.0
            bucket_dist      = 0.0
            bucket_indices   = []

            for i, (f, dist) in enumerate(zip(work_feats, work_dists)):
                bucket_grad_dist += f['properties']['gradient'] * dist
                bucket_dist      += dist
                bucket_indices.append(i)

                if bucket_dist >= window or i == len(work_feats) - 1:
                    avg_grad = bucket_grad_dist / bucket_dist if bucket_dist > 0 else 0.0
                    color    = gradient_color(avg_grad)
                    for j in bucket_indices:
                        way_feats[index_map(j)]['properties'][prop] = color
                    bucket_grad_dist = 0.0
                    bucket_dist      = 0.0
                    bucket_indices   = []

        for f in way_feats:
            f['properties']['colorAvg'] = gradient_color(f['properties']['wayAvgGrad'])


def _way_features_raw(w, node_lat, node_lon, node_elev):
    """Build segment features for a single way, one feature per node pair."""
    nodes = w['nodes']
    coords_ll = [(node_lat[i], node_lon[i]) for i in nodes]
    elevs     = [float(node_elev[i]) for i in nodes]
    features = []
    pending = []

    for i in range(len(nodes) - 1):
        n1, n2 = coords_ll[i], coords_ll[i + 1]
        e1, e2 = elevs[i], elevs[i + 1]
        skipped = False

        if math.isnan(e1) or math.isnan(e2):
            skipped = True
        else:
            dist = haversine(n1[0], n1[1], n2[0], n2[1])
            if dist == 0 or dist < MIN_SEGMENT_M:
                skipped = True
            else:
                grad = round(((e2 - e1) / dist) * 100, 1)
                if abs(grad) < GRADIENT_THRESHOLD:
                    skipped = True

        if skipped:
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
            features.append(_make_feature(coords, grad, w))

    return features


def _way_features_merged(w, node_lat, node_lon, node_elev, min_segment_m):
    """Build segment features for a single way, merging node-pairs into chunks."""
    nodes = w['nodes']
    coords_ll = [(node_lat[i], node_lon[i]) for i in nodes]
    elevs     = [float(node_elev[i]) for i in nodes]
    features = []
    chunk_coords, chunk_elevs, chunk_dist = [coords_ll[0]], [elevs[0]], 0.0

    def flush(chunk_coords, chunk_elevs, chunk_dist):
        e1, e2 = chunk_elevs[0], chunk_elevs[-1]
        if math.isnan(e1) or math.isnan(e2):
            return
        grad = round(((e2 - e1) / chunk_dist) * 100, 1)
        if abs(grad) < GRADIENT_THRESHOLD:
            return
        features.append(_make_feature([[n[1], n[0]] for n in chunk_coords], grad, w))

    for i in range(1, len(nodes)):
        n1, n2 = coords_ll[i - 1], coords_ll[i]
        e1, e2 = elevs[i - 1], elevs[i]
        if math.isnan(e1) or math.isnan(e2):
            if chunk_dist >= min_segment_m:
                flush(chunk_coords, chunk_elevs, chunk_dist)
            chunk_coords, chunk_elevs, chunk_dist = [coords_ll[i]], [elevs[i]], 0.0
            continue

        chunk_coords.append(n2)
        chunk_elevs.append(e2)
        chunk_dist += haversine(n1[0], n1[1], n2[0], n2[1])

        if chunk_dist >= min_segment_m:
            flush(chunk_coords, chunk_elevs, chunk_dist)
            chunk_coords, chunk_elevs, chunk_dist = [coords_ll[i]], [elevs[i]], 0.0

    if len(chunk_coords) >= 2 and chunk_dist > 0:
        if chunk_dist >= min_segment_m:
            flush(chunk_coords, chunk_elevs, chunk_dist)
        elif features and features[-1]['properties']['wayId'] == w['id']:
            tail = [[n[1], n[0]] for n in chunk_coords[1:]]
            features[-1]['geometry']['coordinates'] += tail

    return features


def _way_features(w, node_lat, node_lon, node_elev, min_segment_m):
    if min_segment_m is None:
        return _way_features_raw(w, node_lat, node_lon, node_elev)
    from .climb_cores import should_reverse
    if not should_reverse(w['nodes'], node_lat, node_lon, node_elev):
        return _way_features_merged(w, node_lat, node_lon, node_elev, min_segment_m)
    uphill = {**w, 'nodes': list(reversed(w['nodes']))}
    features = _way_features_merged(uphill, node_lat, node_lon, node_elev, min_segment_m)
    return [_make_feature(list(reversed(feature['geometry']['coordinates'])), -feature['properties']['gradient'], w)
            for feature in reversed(features)]


def build_geojson(ways, node_lat, node_lon, node_elev, min_segment_m=None, way_min_grad=0.0,
                  db_path=None, out_path=None):
    return _write_gradient_outputs(ways, node_lat, node_lon, node_elev,
                                   db_path if db_path is not None else OUT_CLIMBS_DB,
                                   out_path if out_path is not None else OUT_GEOJSON,
                                   min_segment_m, way_min_grad)


def build_climbs_database(ways, node_lat, node_lon, node_elev, db_path, min_segment_m=None):
    return _write_gradient_outputs(ways, node_lat, node_lon, node_elev, db_path, None, min_segment_m, 0.0)


def _write_gradient_outputs(ways, node_lat, node_lon, node_elev, db_path, out_path,
                            min_segment_m, way_min_grad):
    _validate_output_paths([], [db_path] + ([out_path] if out_path is not None else []))
    if min_segment_m is None:
        print('[4/4] Computing gradients (streaming) …')
    else:
        print(f'[4/4] Computing gradients (streaming, {min_segment_m} m chunks) …')

    total_written = 0
    ways_skipped = 0
    climbs_written = 0

    climbs_db = open_climbs_db(Path(db_path))
    with closing(climbs_db), (open(out_path, 'w') if out_path is not None else nullcontext()) as out:
        if out is not None:
            out.write('{"type":"FeatureCollection","features":[')
        first = True

        for w in tqdm(ways, unit='way', desc='  Segments'):
            features = _way_features(w, node_lat, node_lon, node_elev, min_segment_m)

            if not features:
                continue

            _annotate_way_stats(features)

            p = features[0]['properties']
            if w.get('climb', True) and meets_climb_minimum(p['wayDist'], p['wayAvgGrad'], all_steps(w)):
                write_climb_row(climbs_db, features, w, node_lat, node_lon)
                climbs_written += 1

            if out is None:
                continue
            if way_min_grad > 0 and features[0]['properties']['wayAvgGrad'] < way_min_grad:
                ways_skipped += 1
                continue

            _annotate_bucket_colors(features)

            for feat in features:
                if not first:
                    out.write(',')
                out.write(json.dumps(feat, separators=(',', ':')))
                first = False
                total_written += 1

        if out is not None:
            out.write(']}')
        climbs_db.commit()

    if out_path is not None:
        size_mb = Path(out_path).stat().st_size / 1e6
        print(f'\n    {total_written:,} segments written ({ways_skipped:,} ways below {way_min_grad}% avg gradient)')
        print(f'    Saved {out_path} ({size_mb:.1f} MB)')
    db_size_mb = Path(db_path).stat().st_size / 1e6
    print(f'    {climbs_written:,} climbs written to {db_path} ({db_size_mb:.1f} MB)')
    return {'hill_count': climbs_written, 'segment_features': total_written}


# ── Final instructions ─────────────────────────────────────────────────────────

def print_next_steps(db_path=None, ways_path=None):
    ways_path = ways_path if ways_path is not None else OUT_WAYS_GEOJSON
    print('\n' + '─' * 60)
    print('Next steps (install tippecanoe: brew install tippecanoe):')
    print()
    output_arg = f' --output-dir "{Path(db_path).parent}"' if db_path is not None else ''
    print(f'  python -m pipeline --tiles{output_arg}')
    print(f'  tippecanoe -o "{Path(ways_path).parent / "gradients.pmtiles"}" -Z10 -z16 --layer=gradients "{ways_path}"')
    print()
    print('Do not add --drop-*-as-needed: if a tile is too large, tippecanoe should fail')
    print('rather than silently leave gaps in climbs.')
    print('─' * 60)


# ── CLI ────────────────────────────────────────────────────────────────────────

def build_parser():
    ap = argparse.ArgumentParser(description='Vertfinder batch gradient processor')
    ap.add_argument('--osm-file', type=Path, help='Local OSM input; never invokes the UK downloader')
    ap.add_argument('--output-dir', type=Path, help='Directory for generated database and GeoJSON')
    ap.add_argument('--elevation-raster', type=Path, help='Local raster for explicit legacy Skadi sampling')
    ap.add_argument('--database-only', action='store_true', help='Write climbs.db without segment GeoJSON')
    ap.add_argument('--download-elevation', action='store_true',
                    help='Prefetch the selected terrain source for UK bounds and exit')
    ap.add_argument('--elevation-source', choices=('viewfinder', 'copernicus', 'skadi'), default=DEFAULT_ELEVATION_SOURCE,
                    help='Elevation source (default: Viewfinder Panoramas 1 arcsecond, bilinear)')
    ap.add_argument('--elevation-cache', type=Path, default=None, metavar='PATH',
                    help='Tile cache (default: viewfinder_tiles or copernicus_tiles; unused for skadi)')
    ap.add_argument('--bbox', type=float, nargs=4, metavar=('W', 'S', 'E', 'N'),
                    help='Restrict to bounding box, e.g: --bbox -2.7 51.3 -2.4 51.6')
    ap.add_argument('--skip-download', action='store_true',
                    help='Skip only OSM download (use existing file); missing terrain tiles still download')
    ap.add_argument('--merge-segments', type=int, default=None, metavar='M',
                    help=f'Merge OSM node-pairs into chunks of at least M metres (e.g. --merge-segments {MIN_SEGMENT_M}); omit for original per-node-pair behaviour')
    ap.add_argument('--min-prominence', type=float, default=5.0, metavar='M',
                    help='Minimum elevation change in metres to treat a gradient reversal as a new climb/descent (default: 5.0)')
    ap.add_argument('--way-min-grad', type=float, default=0.0, metavar='PCT',
                    help='Exclude ways whose average gradient is below this percentage (e.g. --way-min-grad 3 keeps only climbs/descents averaging ≥3%%)')
    ap.add_argument('--recompute-avg-grad', action='store_true',
                    help=f'Rewrite avg_grad in {OUT_CLIMBS_DB} using {AVG_GRAD_BUCKET_M} m buckets of the stored segments and exit')
    ap.add_argument('--tiles', action='store_true',
                    help=f'Build {OUT_WAYS_GEOJSON} (one feature per way) from {OUT_CLIMBS_DB} for tippecanoe and exit')
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    from .elevation_sources import default_cache
    args.elevation_cache = args.elevation_cache or default_cache(args.elevation_source)
    db_path = args.output_dir / 'climbs.db' if args.output_dir is not None else OUT_CLIMBS_DB
    geojson_path = args.output_dir / 'gradients.geojson' if args.output_dir is not None else OUT_GEOJSON
    ways_path = args.output_dir / 'gradients-ways.geojson' if args.output_dir is not None else OUT_WAYS_GEOJSON
    sources = [args.osm_file or OSM_FILE, args.elevation_raster or ELEV_FILE]
    if args.download_elevation:
        outputs = []
    elif args.tiles:
        sources.append(db_path)
        outputs = [ways_path]
    elif args.recompute_avg_grad:
        outputs = [db_path]
    else:
        outputs = [db_path] + ([] if args.database_only else [geojson_path])
    _validate_output_paths(sources, outputs)
    for output in outputs:
        if args.elevation_source in ('viewfinder', 'copernicus') and output.resolve().is_relative_to(args.elevation_cache.resolve()):
            raise ValueError(f'Output is inside elevation cache: {output}')
    if args.osm_file is not None and not args.osm_file.is_file():
        raise ValueError(f'OSM file not found: {args.osm_file}')
    if args.bbox:
        w, s_, e, n = args.bbox
        args.bbox = (s_, w, n, e)  # reorder to (S, W, N, E) for internal use

    if args.download_elevation:
        if args.elevation_raster is not None:
            raise ValueError('--elevation-raster is a local sampling input, not a download target')
        download_elevation(source=args.elevation_source, cache_dir=args.elevation_cache)
        return

    if args.tiles or args.recompute_avg_grad:
        if not db_path.is_file():
            raise ValueError(f'Database not found: {db_path}')
    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)

    if args.recompute_avg_grad:
        print(f'Recomputing avg_grad in {db_path} …')
        count = recompute_avg_grads(db_path)
        print(f'    {count:,} ways updated')
        return

    if args.tiles:
        print(f'Building {ways_path} from {db_path} …')
        count = build_way_tiles_geojson(db_path, ways_path)
        print(f'    {count:,} way features written to {ways_path}')
        print_next_steps(db_path, ways_path)
        return

    if not args.skip_download and args.osm_file is None:
        download_osm()

    ways, node_lat, node_lon = extract_ways(bbox=args.bbox, osm_file=args.osm_file)
    ways      = merge_connected_ways(ways)
    node_elev = lookup_elevations(node_lat, node_lon, source=args.elevation_source,
                                  cache_dir=args.elevation_cache, elevation_raster=args.elevation_raster)
    ways      = split_ways_at_direction_changes(ways, node_elev, min_prominence_m=args.min_prominence)
    ways      = trim_ways_to_climb_cores(ways, node_lat, node_lon, node_elev, min_segment_m=args.merge_segments)
    if args.database_only:
        build_climbs_database(ways, node_lat, node_lon, node_elev, db_path, min_segment_m=args.merge_segments)
    else:
        build_geojson(ways, node_lat, node_lon, node_elev, min_segment_m=args.merge_segments,
                      way_min_grad=args.way_min_grad, db_path=db_path, out_path=geojson_path)
    from .dataset_metadata import write_metadata
    write_metadata(db_path, [args.elevation_source])
    print_next_steps(db_path, ways_path)


if __name__ == '__main__':
    main()
