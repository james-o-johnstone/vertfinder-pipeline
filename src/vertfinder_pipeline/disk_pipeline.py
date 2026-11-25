"""Sample node heights into their own file and write climbs.db from a disk-backed graph, one chain at a time."""

import array
import math
import sqlite3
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
    heights_path: str | Path,
    cache_dir: str | Path,
    *,
    batch_size: int = 262144,
    cache_bytes: int = 2 * 1024**3,
    elevation_source: str = 'copernicus',
) -> JsonObject:
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError('Elevation batch size must be a positive integer')
    sampler = make_sampler(elevation_source, cache_dir, cache_bytes=cache_bytes)
    heights_file = Path(heights_path)
    heights_file.unlink(missing_ok=True)
    total = store.db.execute('SELECT count(*) FROM nodes').fetchone()[0]
    valid = sampled = 0
    with closing(sqlite3.connect(heights_file)) as heights:
        heights.executescript("""
            CREATE TABLE heights(id INTEGER PRIMARY KEY, elevation REAL);
            CREATE TABLE elevation_inputs(source TEXT, tile TEXT, sha256 TEXT, PRIMARY KEY(source, tile));
        """)
        cursor = store.db.execute('SELECT id,latitude,longitude FROM nodes ORDER BY id')
        while batch := cursor.fetchmany(batch_size):
            store.check_disk()
            identifiers, latitudes, longitudes = zip(*batch, strict=True)
            values = sampler.sample(latitudes, longitudes)
            heights.executemany(
                'INSERT OR IGNORE INTO elevation_inputs VALUES (?,?,?)',
                ((elevation_source, name, digest) for name, digest in sampler.store.used_tiles.items()),
            )
            heights.executemany(
                'INSERT INTO heights VALUES (?,?)',
                (
                    (identifier, float(height))
                    for identifier, height in zip(identifiers, values, strict=True)
                    if math.isfinite(height)
                ),
            )
            heights.commit()
            valid += int(np.isfinite(values).sum())
            sampled += len(batch)
            store.checkpoint(f'elevations: {sampled:,} of {total:,} sampled', len(batch))
        inputs = [
            {'source': source, 'tile': tile, 'sha256': digest}
            for source, tile, digest in heights.execute(
                'SELECT source,tile,sha256 FROM elevation_inputs ORDER BY source,tile'
            )
        ]
    return {
        'valid_elevation_nodes': valid,
        'missing_elevation_nodes': total - valid,
        'sampled_elevation_nodes': sampled,
        'elevation_inputs': inputs,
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
    store: GraphStore,
    db_path: str | Path,
    *,
    elevation_source: str | None = None,
    min_prominence_m: float = process.DEFAULT_MIN_PROMINENCE_M,
) -> dict[str, int]:
    hills = split_count = trimmed_count = 0
    with closing(process.open_climbs_db(Path(db_path))) as db:
        for way, latitudes, longitudes, elevations in iter_local_chains(store):
            children = process.split_ways_at_direction_changes(
                [way], elevations, min_prominence_m=min_prominence_m, quiet=True
            )
            split_count += len(children)
            children = process.trim_ways_to_climb_cores(children, latitudes, longitudes, elevations, quiet=True)
            trimmed_count += len(children)
            hills += sum(
                process.write_climb_if_qualifying(db, child, latitudes, longitudes, elevations) for child in children
            )
            if split_count % store.batch_size < len(children):
                db.commit()
            store.checkpoint(f'database: {split_count:,} split ways, {hills:,} qualifying climbs', len(children))
        db.commit()
    if elevation_source is not None:
        from .dataset_metadata import write_metadata

        write_metadata(db_path, [elevation_source])
    return {'hill_count': hills, 'split_ways': split_count, 'trimmed_ways': trimmed_count}
