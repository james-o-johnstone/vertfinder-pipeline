import array
import hashlib
import math
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import numpy as np

from . import process
from .disk_chaining import iter_chains
from .disk_graph import GraphStore
from .elevation_sources import make_sampler
from .models import Float32Array, Float64Array, JsonObject, Way


def sample_graph_elevations(
    store: GraphStore,
    cache_dir: str | Path,
    *,
    batch_size: int = 262144,
    cache_bytes: int = 2 * 1024**3,
    elevation_source: str = 'copernicus',
) -> JsonObject:
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError('Elevation batch size must be a positive integer')
    sampler = make_sampler(elevation_source, cache_dir, cache_bytes=cache_bytes)
    total, reused = store.db.execute('SELECT count(*),count(elevation) FROM nodes').fetchone()
    store.db.execute("""CREATE TABLE IF NOT EXISTS elevation_inputs(
        source TEXT,tile TEXT,sha256 TEXT,PRIMARY KEY(source,tile))""")
    provenance = store.db.execute('SELECT source,tile,sha256 FROM elevation_inputs').fetchall()
    if any(source != elevation_source for source, _, _ in provenance):
        raise ValueError('Stored heights use another elevation source')
    if elevation_source == 'viewfinder' and reused and not provenance:
        raise ValueError('Stored Viewfinder heights require sampled tile provenance')
    for _, name, expected in provenance:
        if Path(name).name != name:
            raise ValueError('Invalid sampled elevation tile name')
        path = Path(cache_dir) / name
        if not path.is_file() and not sampler.store.download(path):
            raise ValueError(f'Previously sampled elevation tile is unavailable: {name}')
        with path.open('rb') as tile:
            actual = hashlib.file_digest(tile, 'sha256').hexdigest()
        if actual != expected:
            raise ValueError(f'Previously sampled elevation tile changed: {name}')
        sampler.store.used_tiles[name] = expected
    valid, sampled = reused, 0
    last_id: int | None = None
    print(f'    elevations: reusing {reused:,} stored heights; {total - reused:,} nodes remain', flush=True)
    while True:
        predicate, parameters = ('', ()) if last_id is None else ('AND id>?', (last_id,))
        batch = store.db.execute(
            f"""SELECT id,latitude,longitude FROM nodes
            WHERE elevation IS NULL {predicate} ORDER BY id LIMIT ?""",
            (*parameters, batch_size),
        ).fetchall()
        if not batch:
            break
        store.check_disk()
        identifiers, latitudes, longitudes = zip(*batch, strict=True)
        heights = sampler.sample(latitudes, longitudes)
        store.db.executemany(
            'INSERT OR IGNORE INTO elevation_inputs VALUES (?,?,?)',
            ((elevation_source, name, digest) for name, digest in sampler.store.used_tiles.items()),
        )
        store.db.executemany(
            'UPDATE nodes SET elevation=? WHERE id=?',
            (
                (float(height) if math.isfinite(height) else None, identifier)
                for identifier, height in zip(identifiers, heights, strict=True)
            ),
        )
        valid += int(np.isfinite(heights).sum())
        sampled += len(batch)
        last_id = batch[-1][0]
        store.db.commit()
        store.checkpoint(f'elevations: {sampled:,} newly sampled, {reused:,} reused, {total:,} total', len(batch))
    if reused + sampled != total:
        raise RuntimeError('Elevation continuation did not visit every pending node')
    return {
        'valid_elevation_nodes': valid,
        'missing_elevation_nodes': total - valid,
        'elevation_inputs': [
            {'source': source, 'tile': tile, 'sha256': digest}
            for source, tile, digest in store.db.execute(
                'SELECT source,tile,sha256 FROM elevation_inputs ORDER BY source,tile'
            )
        ],
        'reused_elevation_nodes': reused,
        'sampled_elevation_nodes': sampled,
    }


def iter_local_chains(store: GraphStore) -> Iterator[tuple[Way, Float64Array, Float64Array, Float32Array]]:
    for way in iter_chains(store):
        references = list(dict.fromkeys(way['nodes']))
        coordinates = store.coordinates(references)
        if len(coordinates) != len(references):
            raise ValueError(f'Missing chain coordinates: {way["id"]}')
        positions = {node: index for index, node in enumerate(references)}
        local: Way = {**way, 'nodes': array.array('I', (positions[node] for node in way['nodes']))}
        latitudes = np.array([coordinates[n][0] for n in references], dtype=np.float64)
        longitudes = np.array([coordinates[n][1] for n in references], dtype=np.float64)
        elevations = np.array(
            [coordinates[n][2] if coordinates[n][2] is not None else np.nan for n in references], dtype=np.float32
        )
        yield local, latitudes, longitudes, elevations


def write_graph_climbs(
    store: GraphStore, db_path: str | Path, *, elevation_source: str | None = None
) -> dict[str, int]:
    hills = split_count = trimmed_count = 0
    with closing(process.open_climbs_db(Path(db_path))) as db:
        for way, latitudes, longitudes, elevations in iter_local_chains(store):
            children = process.split_ways_at_direction_changes([way], elevations, min_prominence_m=5, quiet=True)
            split_count += len(children)
            children = process.trim_ways_to_climb_cores(children, latitudes, longitudes, elevations, quiet=True)
            trimmed_count += len(children)
            for child in children:
                if not child.get('climb', True):
                    continue
                features = process._way_features(child, latitudes, longitudes, elevations)
                if not features:
                    continue
                process._annotate_way_stats(features)
                properties = features[0]['properties']
                if process.meets_climb_minimum(
                    properties['wayDist'], properties['wayAvgGrad'], process.all_steps(child)
                ):
                    process.write_climb_row(db, features, child, latitudes, longitudes)
                    hills += 1
            if split_count % store.batch_size < len(children):
                db.commit()
            store.checkpoint(f'database: {split_count:,} split ways, {hills:,} qualifying climbs', len(children))
        db.commit()
    if elevation_source is not None:
        from .dataset_metadata import write_metadata

        write_metadata(db_path, [elevation_source])
    return {'hill_count': hills, 'split_ways': split_count, 'trimmed_ways': trimmed_count}
