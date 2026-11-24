"""Read, write and merge the provenance stored in a climbs.db: elevation sources and climb-core model."""

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

from .models import JsonObject

CORE_MODEL = 'native-node-v1'
SOURCES = {'viewfinder', 'copernicus'}


def _checked(value: Any) -> JsonObject:
    if (
        not isinstance(value, dict)
        or value.get('version') != 1
        or not isinstance(value.get('elevationSources'), list)
        or any(not isinstance(source, str) or source not in SOURCES for source in value['elevationSources'])
        or not isinstance(value.get('coreModel'), str)
        or type(value.get('complete')) is not bool
    ):
        raise ValueError('Invalid dataset provenance')
    return {
        'version': 1,
        'elevationSources': sorted(set(value['elevationSources'])),
        'coreModel': value['coreModel'],
        'complete': value['complete'],
    }


def read_metadata(path: str | Path) -> JsonObject:
    unknown = {'version': 1, 'elevationSources': [], 'coreModel': 'unknown', 'complete': False}
    with closing(sqlite3.connect(f'{Path(path).resolve().as_uri()}?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dataset_metadata'").fetchone():
            return unknown
        row = db.execute("SELECT value FROM dataset_metadata WHERE key='provenance'").fetchone()
    return _checked(json.loads(row[0])) if row else unknown


def write_metadata(
    path: str | Path, sources: Iterable[str], *, core_model: str = CORE_MODEL, complete: bool = True
) -> JsonObject:
    value = _checked({'version': 1, 'elevationSources': list(sources), 'coreModel': core_model, 'complete': complete})
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS dataset_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        db.execute(
            "INSERT INTO dataset_metadata VALUES ('provenance',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value, sort_keys=True, separators=(',', ':')),),
        )
    return value


def merge_metadata(values: Iterable[JsonObject]) -> JsonObject:
    values = [_checked(value) for value in values]
    models = {value['coreModel'] for value in values}
    return {
        'version': 1,
        'elevationSources': sorted({source for value in values for source in value['elevationSources']}),
        'coreModel': next(iter(models)) if len(models) == 1 else 'mixed',
        'complete': bool(values) and all(value['complete'] for value in values),
    }
