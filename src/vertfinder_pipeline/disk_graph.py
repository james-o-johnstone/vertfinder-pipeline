"""SQLite-backed graph store: eligible ways and node coordinates extracted from OSM, with heights attached read-only."""

import array
import json
import shutil
import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from pathlib import Path

import osmium

from . import process
from .models import Bounds, Way

type NodeCoordinates = tuple[float, float, float | None]


def pack_nodes(nodes: Iterable[int]) -> bytes:
    return array.array('q', nodes).tobytes()


def unpack_nodes(blob: bytes) -> array.array[int]:
    result = array.array('q')
    result.frombytes(blob)
    return result


class GraphStore(AbstractContextManager['GraphStore', None]):
    def __init__(
        self,
        path: str | Path,
        *,
        batch_size: int = 4096,
        min_free_disk_gib: float = 30,
        readonly: bool = False,
        heights: str | Path | None = None,
    ) -> None:
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError('batch_size must be positive')
        self.path = Path(path)
        self.batch_size = batch_size
        self.min_free_disk_gib = min_free_disk_gib
        self.heights = heights is not None
        if readonly:
            self.db = sqlite3.connect(f'{self.path.resolve().as_uri()}?mode=ro', uri=True)
        else:
            self.db = sqlite3.connect(self.path)
        self.db.execute('PRAGMA cache_size=-32768')
        self.db.execute('PRAGMA temp_store=FILE')
        self.db.execute('PRAGMA mmap_size=0')
        if not readonly:
            self.db.execute('PRAGMA journal_mode=DELETE')
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS raw_ways (
                    id INTEGER PRIMARY KEY, tags TEXT NOT NULL, pavement INTEGER NOT NULL, nodes BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nodes (
                    id INTEGER PRIMARY KEY, latitude REAL CHECK(latitude BETWEEN -90 AND 90),
                    longitude REAL CHECK(longitude BETWEEN -180 AND 180)
                );
            """)
        if heights is not None:
            self.db.execute('ATTACH DATABASE ? AS heights', (f'{Path(heights).resolve().as_uri()}?mode=ro',))
        self.operations = 0
        self.last_progress = time.monotonic()

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def checkpoint(self, label: str, count: int = 1) -> None:
        self.operations += count
        if self.operations >= self.batch_size:
            self.db.commit()
            self.operations = 0
            self.check_disk()
        if time.monotonic() - self.last_progress >= 10:
            print(f'    {label}', flush=True)
            self.last_progress = time.monotonic()

    def check_disk(self) -> None:
        if shutil.disk_usage(self.path.parent).free < self.min_free_disk_gib * 1024**3:
            raise RuntimeError('Insufficient free disk for graph spool')

    def coordinates(self, refs: Sequence[int]) -> dict[int, NodeCoordinates]:
        result: dict[int, NodeCoordinates] = {}
        for start in range(0, len(refs), 500):
            batch = refs[start : start + 500]
            marks = ','.join('?' for _ in batch)
            elevation, join = (
                ('h.elevation', 'LEFT JOIN heights.heights h ON h.id=n.id') if self.heights else ('NULL', '')
            )
            result.update(
                (n, (lat, lon, height))
                for n, lat, lon, height in self.db.execute(
                    f'SELECT n.id,n.latitude,n.longitude,{elevation} FROM nodes n {join} '
                    f'WHERE n.id IN ({marks}) AND n.latitude IS NOT NULL',
                    batch,
                )
            )
        return result

    def iter_source_ways(self) -> Iterator[Way]:
        for identifier, encoded_tags, pavement, blob in self.db.execute('SELECT * FROM raw_ways ORDER BY id'):
            original = unpack_nodes(blob)
            valid = self.coordinates(original)
            nodes = array.array('q')
            ranges: list[tuple[int, int, int, int]] = []
            previous: int | None = None
            start = source_start = 0
            for ordinal, ref in enumerate(original):
                if ref not in valid:
                    continue
                if previous is None:
                    source_start = ordinal
                elif ordinal != previous + 1:
                    if len(nodes) - 1 > start:
                        ranges.append((start, len(nodes) - 1, source_start, previous))
                    start, source_start = len(nodes), ordinal
                nodes.append(ref)
                previous = ordinal
            if len(nodes) < 2 or previous is None:
                continue
            if len(nodes) - 1 > start:
                ranges.append((start, len(nodes) - 1, source_start, previous))
            tags = json.loads(encoded_tags)
            yield {
                'id': identifier,
                'nodes': nodes,
                'name': tags.get('name', ''),
                'highway': tags['highway'],
                'pavement': bool(pavement),
                'source_parts': [
                    {
                        'way_id': identifier,
                        'start': lo,
                        'end': hi,
                        'source_start': slo,
                        'source_end': shi,
                        'reversed': False,
                        'tags': tags,
                        'pavement': bool(pavement),
                    }
                    for lo, hi, slo, shi in ranges
                ],
            }

    def iter_node_batches(self) -> Iterator[list[tuple[int, float, float]]]:
        cursor = self.db.execute('SELECT id,latitude,longitude FROM nodes WHERE latitude IS NOT NULL ORDER BY id')
        while batch := cursor.fetchmany(self.batch_size):
            yield batch


def extract_graph(osm_file: str | Path, store: GraphStore, *, bbox: Bounds | None = None) -> dict[str, int]:
    """Spool eligible ways and their node coordinates into store; bbox is (west, south, east, north)."""

    class Ways(osmium.SimpleHandler):
        def __init__(self) -> None:
            super().__init__()
            self.count = 0

        def way(self, way: osmium.osm.Way) -> None:
            highway = process.highway_of(way.tags)
            if (
                way.tags.get('highway') not in process.HIGHWAY_TYPES
                or highway is None
                or not process.is_runnable_way(way.tags)
            ):
                return
            refs = [n.ref for n in way.nodes]
            if len(refs) < 2:
                return
            tags = {
                key: value
                for key, value in way.tags
                if key in process.SOURCE_TAG_KEYS or key.startswith(process.SOURCE_TAG_PREFIXES)
            }
            tags['highway'] = highway
            record = (json.dumps(tags, sort_keys=True), int(process.has_pavement(way.tags)), pack_nodes(refs))
            existing = store.db.execute('SELECT tags,pavement,nodes FROM raw_ways WHERE id=?', (way.id,)).fetchone()
            if existing is not None:
                if existing != record:
                    raise ValueError(f'conflicting source way {way.id}')
                return
            store.db.execute('INSERT INTO raw_ways VALUES (?,?,?,?)', (way.id, *record))
            store.db.executemany('INSERT OR IGNORE INTO nodes(id) VALUES (?)', ((ref,) for ref in refs))
            self.count += 1
            store.checkpoint(f'extract: {self.count:,} eligible ways', len(refs))

    class Nodes(osmium.SimpleHandler):
        def __init__(self) -> None:
            super().__init__()
            self.pending: list[tuple[float, float, float, float, int]] = []
            self.count = 0

        def flush(self) -> None:
            try:
                store.db.executemany(
                    """UPDATE nodes SET
                    latitude=CASE WHEN latitude IS NULL OR (latitude=? AND longitude=?) THEN ? ELSE 1000 END,
                    longitude=? WHERE id=?""",
                    self.pending,
                )
            except sqlite3.IntegrityError as error:
                raise ValueError('conflicting node coordinates') from error
            self.count += len(self.pending)
            store.checkpoint(f'extract: {self.count:,} node coordinates scanned', len(self.pending))
            self.pending.clear()

        def node(self, node: osmium.osm.Node) -> None:
            if not node.location.valid():
                return
            lat, lon = node.location.lat, node.location.lon
            if bbox:
                west, south, east, north = bbox
                if not (south <= lat <= north and west <= lon <= east):
                    return
            self.pending.append((lat, lon, lat, lon, node.id))
            if len(self.pending) >= store.batch_size:
                self.flush()

    store.check_disk()
    print('    extract: streaming source ways to disk', flush=True)
    Ways().apply_file(str(osm_file))
    store.db.commit()
    print('    extract: resolving referenced node coordinates', flush=True)
    handler = Nodes()
    handler.apply_file(str(osm_file))
    handler.flush()
    # Only nodes of ways retained by the reference extractor contribute to its counts.
    store.db.execute('CREATE TABLE retained_nodes(id INTEGER PRIMARY KEY)')
    count = 0
    for way in store.iter_source_ways():
        store.db.executemany('INSERT OR IGNORE INTO retained_nodes VALUES (?)', ((n,) for n in way['nodes']))
        count += 1
        store.checkpoint(f'extract: {count:,} valid ways', len(way['nodes']))
    store.db.execute('DELETE FROM nodes WHERE id NOT IN (SELECT id FROM retained_nodes)')
    store.db.execute('DROP TABLE retained_nodes')
    store.db.commit()
    return {'input_ways': count, 'unique_nodes': store.db.execute('SELECT count(*) FROM nodes').fetchone()[0]}
