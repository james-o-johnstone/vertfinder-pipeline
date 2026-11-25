"""Ownership audit: prove no running-eligible way or node is shared between workflow groups."""

import re
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import osmium

from . import process
from .files import check_disk, hash_file, validate_output_paths
from .models import JsonObject
from .osm_acquisition import osm_timestamp_or_none


def _timestamps(groups: Sequence[JsonObject]) -> dict[str, str | None]:
    timestamps: dict[str, str | None] = {}
    for group in groups:
        actual = osm_timestamp_or_none(group['osm_file'])
        snapshot = group.get('snapshot')
        if snapshot is not None and actual != snapshot:
            raise ValueError(f'{group["id"]}: OSM timestamp {actual} does not match snapshot {snapshot}')
        timestamps[group['id']] = actual
    return timestamps


def audit_ownership(
    group_list: Sequence[JsonObject], database_path: str | Path, min_free_disk_gib: float = 30
) -> JsonObject:
    if not group_list or len({group['id'] for group in group_list}) != len(group_list):
        raise ValueError('Distinct ownership groups are required')
    groups = sorted(group_list, key=lambda group: group['id'])
    for group in groups:
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', group['id']):
            raise ValueError('Invalid ownership group id')
    paths = [Path(group['osm_file']).resolve() for group in groups]
    database = Path(database_path).absolute()
    validate_output_paths(paths, [database])
    if database.exists() or database.is_symlink():
        raise ValueError('Ownership database must be a fresh output')
    timestamps = _timestamps(groups)
    hashes = {str(path): hash_file(path) for path in paths}
    if _timestamps(groups) != timestamps:
        raise ValueError('Ownership source timestamp changed')
    database.parent.mkdir(parents=True, exist_ok=True)
    check_disk(database.parent, min_free_disk_gib)
    pool = osmium.io.ThreadPool(4)
    with closing(sqlite3.connect(database)) as db:
        db.execute('PRAGMA journal_mode=OFF')
        db.execute('PRAGMA temp_store=FILE')
        db.execute('PRAGMA cache_size=-16384')
        db.execute(
            'CREATE TABLE owners(kind INTEGER,id INTEGER,group_number INTEGER,'
            'PRIMARY KEY(kind,id,group_number)) WITHOUT ROWID'
        )
        batch: list[tuple[int, int, int]] = []
        for number, path in enumerate(paths):
            print(f'ownership: scanning {groups[number]["id"]}', file=sys.stderr, flush=True)
            last = -1
            count = 0
            processor = osmium.FileProcessor(str(path), osmium.osm.WAY, thread_pool=pool)
            processor.with_filter(osmium.filter.KeyFilter('highway'))
            for way in processor:
                if not isinstance(way, osmium.osm.Way):
                    continue
                if way.id <= last:
                    raise ValueError('Ownership input ways must be sorted with unique IDs')
                last = way.id
                if way.tags.get('highway') not in process.HIGHWAY_TYPES or not process.is_runnable_way(way.tags):
                    continue
                batch.append((0, way.id, number))
                for node in way.nodes:
                    batch.append((1, node.ref, number))
                    if len(batch) >= 8192:
                        db.executemany('INSERT OR IGNORE INTO owners VALUES (?,?,?)', batch)
                        batch.clear()
                count += 1
                if count % 100000 == 0:
                    db.commit()
                    check_disk(database.parent, min_free_disk_gib)
                    print(f'ownership: {groups[number]["id"]}: {count:,} eligible ways', file=sys.stderr, flush=True)
            if batch:
                db.executemany('INSERT OR IGNORE INTO owners VALUES (?,?,?)', batch)
                batch.clear()
            db.commit()
            check_disk(database.parent, min_free_disk_gib)
        print('ownership: checking cross-group references', file=sys.stderr, flush=True)
        conflict = db.execute(
            'SELECT kind,id FROM owners GROUP BY kind,id HAVING count(*)>1 ORDER BY kind,id LIMIT 1'
        ).fetchone()
        if conflict:
            kind, identifier = conflict
            owners = [
                groups[row[0]]['id']
                for row in db.execute(
                    'SELECT group_number FROM owners WHERE kind=? AND id=? ORDER BY group_number', (kind, identifier)
                )
            ]
            raise ValueError(f'Shared eligible {"way" if kind == 0 else "node"} {identifier}: {", ".join(owners)}')
        counts = {
            group['id']: {'eligible_ways': 0, 'referenced_nodes': 0, 'osm_timestamp': timestamps[group['id']]}
            for group in groups
        }
        for number, kind, count in db.execute(
            'SELECT group_number,kind,count(*) FROM owners GROUP BY group_number,kind'
        ):
            counts[groups[number]['id']]['eligible_ways' if kind == 0 else 'referenced_nodes'] = count
    if hashes != {str(path): hash_file(path) for path in paths}:
        raise ValueError('Source changed during ownership audit')
    if _timestamps(groups) != timestamps:
        raise ValueError('Source timestamp changed during audit')
    return {
        'status': 'completed',
        'groups': counts,
        'source_hashes': hashes,
        'database_sha256': hash_file(database),
        'database_bytes': database.stat().st_size,
    }
