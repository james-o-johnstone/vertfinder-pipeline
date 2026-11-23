import hashlib
import importlib.metadata
import json
import re
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import osmium

from . import process
from .models import JsonObject
from .osm_acquisition import osm_timestamp
from .regional_build import _check_disk, hash_file


def ownership_signature() -> str:
    value = {
        'code': hash_file(Path(__file__)),
        'eligibility': hash_file(Path(process.__file__)),
        'python': sys.version,
        'osmium': importlib.metadata.version('osmium'),
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def audit_ownership(
    group_list: Sequence[JsonObject], database_path: str | Path, expected_timestamp: str, min_free_disk_gib: float = 30
) -> JsonObject:
    if not group_list or len({group['id'] for group in group_list}) != len(group_list):
        raise ValueError('Distinct ownership groups are required')
    groups = sorted(group_list, key=lambda group: group['id'])
    for group in groups:
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', group['id']):
            raise ValueError('Invalid ownership group id')
    paths = [Path(group['osm_file']).resolve() for group in groups]
    database = Path(database_path).absolute()
    process._validate_output_paths(paths, [database])
    if database.exists() or database.is_symlink():
        raise ValueError('Ownership database must be a fresh output')
    if any(osm_timestamp(path) != expected_timestamp for path in paths):
        raise ValueError('Ownership source timestamp mismatch')
    hashes = {str(path): hash_file(path) for path in paths}
    if any(osm_timestamp(path) != expected_timestamp for path in paths):
        raise ValueError('Ownership source timestamp changed')
    signature = ownership_signature()
    database.parent.mkdir(parents=True, exist_ok=True)
    config = {'min_free_disk_gib': min_free_disk_gib}
    _check_disk(config, database.parent)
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
                    _check_disk(config, database.parent)
                    print(f'ownership: {groups[number]["id"]}: {count:,} eligible ways', file=sys.stderr, flush=True)
            if batch:
                db.executemany('INSERT OR IGNORE INTO owners VALUES (?,?,?)', batch)
                batch.clear()
            db.commit()
            _check_disk(config, database.parent)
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
        counts = {group['id']: {'eligible_ways': 0, 'referenced_nodes': 0} for group in groups}
        for number, kind, count in db.execute(
            'SELECT group_number,kind,count(*) FROM owners GROUP BY group_number,kind'
        ):
            counts[groups[number]['id']]['eligible_ways' if kind == 0 else 'referenced_nodes'] = count
    if hashes != {str(path): hash_file(path) for path in paths}:
        raise ValueError('Source changed during ownership audit')
    if any(osm_timestamp(path) != expected_timestamp for path in paths) or ownership_signature() != signature:
        raise ValueError('Source timestamp or eligibility code changed during audit')
    return {
        'status': 'completed',
        'groups': counts,
        'source_hashes': hashes,
        'osm_timestamp': expected_timestamp,
        'eligibility_signature': signature,
        'database_sha256': hash_file(database),
        'database_bytes': database.stat().st_size,
    }
