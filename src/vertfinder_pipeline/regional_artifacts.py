"""Validate built climb databases, way GeoJSON and PMTiles, and hash artifacts for reports."""

import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, TextIO

from . import process
from .files import hash_file
from .gap_model import gap_dist
from .models import JsonObject
from .toolchain import PACKAGE, node_executable
from .validation import is_finite


def open_readonly_database(database: str | Path) -> sqlite3.Connection:
    path = Path(database).resolve()
    if not path.is_file():
        raise ValueError(f'Database missing: {path}')
    return sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)


def _coordinates(line: object) -> None:
    if not isinstance(line, list) or len(line) < 2:
        raise ValueError('Geometry must contain at least two coordinates')
    for position in line:
        if (
            not isinstance(position, list)
            or len(position) != 2
            or not all(is_finite(value) for value in position)
            or not -180 <= position[0] <= 180
            or not -90 <= position[1] <= 90
        ):
            raise ValueError('Invalid geometry coordinate')


def validate_database(path: str | Path) -> dict[str, int]:
    try:
        with closing(open_readonly_database(path)) as db:
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('SQLite integrity check failed')
            for query in (
                'SELECT count(*) FROM climbs c LEFT JOIN way_geometry g ON c.way_id=g.way_id WHERE g.way_id IS NULL',
                'SELECT count(*) FROM way_geometry g LEFT JOIN climbs c ON c.way_id=g.way_id WHERE c.way_id IS NULL',
                'SELECT count(*) FROM climbs c LEFT JOIN climbs_rtree r ON c.rowid=r.id WHERE r.id IS NULL',
                'SELECT count(*) FROM climbs_rtree r LEFT JOIN climbs c ON c.rowid=r.id WHERE c.way_id IS NULL',
            ):
                if db.execute(query).fetchone()[0]:
                    raise ValueError('Inconsistent climbs/geometry/RTree rows')
            count = 0
            rows = db.execute("""SELECT c.way_id,c.dist_m,c.avg_grad,c.lat,c.lon,c.pavement,c.has_steps,c.gap_dist_m,
                                 g.geometry,r.min_lat,r.max_lat,r.min_lon,r.max_lon
                                 FROM climbs c JOIN way_geometry g ON c.way_id=g.way_id
                                 JOIN climbs_rtree r ON r.id=c.rowid""")
            for (
                identifier,
                distance,
                gradient,
                lat,
                lon,
                pavement,
                steps,
                gap_distance,
                geometry,
                south,
                north,
                west,
                east,
            ) in rows:
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or not all(is_finite(value) for value in (distance, gradient, lat, lon, gap_distance))
                    or not -90 <= lat <= 90
                    or not -180 <= lon <= 180
                    or pavement not in (0, 1)
                    or steps not in (0, 1)
                    or not (
                        process.meets_climb_minimum(distance, gradient)
                        or (steps and process.meets_climb_minimum(distance, gradient, steps_only=True))
                    )
                ):
                    raise ValueError(f'Invalid hill statistics: {identifier}')
                if not (
                    south <= lat <= north and west <= lon <= east and north - south < 0.0001 and east - west < 0.0001
                ):
                    raise ValueError(f'RTree coordinates disagree: {identifier}')
                segments = json.loads(geometry)
                if not isinstance(segments, list) or not segments:
                    raise ValueError(f'Empty hill geometry: {identifier}')
                grad_dist: list[tuple[float, float]] = []
                for segment in segments:
                    _coordinates(segment['coords'])
                    if not is_finite(segment['gradient']):
                        raise ValueError('Invalid segment gradient')
                    grad_dist.append((segment['gradient'], process.segment_dist(segment['coords'])))
                if (
                    abs(round(sum(dist for _, dist in grad_dist), 1) - distance) > 0.01
                    or abs(round(process.bucketed_avg_grad(grad_dist), 2) - gradient) > 0.001
                    or abs(round(gap_dist(grad_dist), 1) - gap_distance) > 0.01
                ):
                    raise ValueError(f'Geometry/statistics disagree: {identifier}')
                count += 1
            return {'hill_count': count}
    except (sqlite3.Error, KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError(f'Invalid database {path}: {error}') from error


class _JSONStream:
    def __init__(self, source: TextIO) -> None:
        self.source = source
        self.buffer = ''
        self.eof = False
        self.decoder = json.JSONDecoder()

    def _fill(self) -> None:
        chunk = self.source.read(65536)
        self.buffer += chunk
        self.eof = not chunk

    def peek(self) -> str:
        self.buffer = self.buffer.lstrip()
        while not self.buffer and not self.eof:
            self._fill()
            self.buffer = self.buffer.lstrip()
        return self.buffer[:1]

    def take(self, character: str) -> None:
        if self.peek() != character:
            raise ValueError(f'Expected GeoJSON token {character}')
        self.buffer = self.buffer[1:]

    def value(self) -> Any:
        self.peek()
        while True:
            try:
                result, end = self.decoder.raw_decode(self.buffer)
                self.buffer = self.buffer[end:]
                return result
            except json.JSONDecodeError as error:
                if self.eof:
                    raise ValueError('Truncated/invalid GeoJSON') from error
                self._fill()


def _features(path: str | Path) -> Iterator[Any]:
    with Path(path).open() as source:
        stream = _JSONStream(source)
        stream.take('{')
        fields: set[str] = set()
        collection_type = None
        while stream.peek() != '}':
            key = stream.value()
            if not isinstance(key, str) or key in fields:
                raise ValueError('Invalid or duplicate FeatureCollection key')
            fields.add(key)
            stream.take(':')
            if key == 'features':
                stream.take('[')
                if stream.peek() != ']':
                    while True:
                        yield stream.value()
                        if stream.peek() == ']':
                            break
                        stream.take(',')
                stream.take(']')
            else:
                value = stream.value()
                if key == 'type':
                    collection_type = value
            if stream.peek() == '}':
                break
            stream.take(',')
            if stream.peek() == '}':
                raise ValueError('Trailing comma in FeatureCollection')
        stream.take('}')
        if stream.peek() or collection_type != 'FeatureCollection' or 'features' not in fields:
            raise ValueError('Invalid FeatureCollection')


def _feature_hash(feature: object) -> str:
    return hashlib.sha256(
        json.dumps(feature, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    ).hexdigest()


def validate_way_geojson(path: str | Path, database: str | Path) -> dict[str, int]:
    try:
        with closing(open_readonly_database(database)) as db:
            db.execute('CREATE TEMP TABLE expected_features (digest TEXT PRIMARY KEY, remaining INTEGER)')
            for identifier, highway, distance, gradient, pavement, steps, gap_distance, geometry in db.execute(
                """SELECT c.way_id,c.highway,c.dist_m,c.avg_grad,c.pavement,c.has_steps,c.gap_dist_m,g.geometry
                       FROM climbs c JOIN way_geometry g ON c.way_id=g.way_id"""
            ):
                for feature in process.way_tile_features(
                    identifier, highway, distance, gradient, pavement, steps, json.loads(geometry), gap_distance
                ):
                    db.execute(
                        """INSERT INTO expected_features VALUES (?,1)
                                  ON CONFLICT(digest) DO UPDATE SET remaining=remaining+1""",
                        (_feature_hash(feature),),
                    )
            count = 0
            for feature in _features(path):
                if feature.get('type') != 'Feature' or feature['geometry']['type'] != 'LineString':
                    raise ValueError('Invalid way tile feature')
                _coordinates(feature['geometry']['coordinates'])
                updated = db.execute(
                    """UPDATE expected_features SET remaining=remaining-1
                                        WHERE digest=? AND remaining>0""",
                    (_feature_hash(feature),),
                )
                if not updated.rowcount:
                    raise ValueError('Extra, duplicate or changed way tile feature')
                count += 1
            if db.execute('SELECT count(*) FROM expected_features WHERE remaining!=0').fetchone()[0]:
                raise ValueError('Missing way tile features')
            return {'tile_features': count}
    except (OSError, sqlite3.Error, AttributeError, KeyError, TypeError) as error:
        raise ValueError(f'Invalid way GeoJSON {path}: {error}') from error


def hash_artifacts(attempt: str | Path, names: Iterable[str]) -> dict[str, dict[str, Any]]:
    return {
        name: {'sha256': hash_file(Path(attempt) / name), 'bytes': (Path(attempt) / name).stat().st_size}
        for name in names
    }


def validate_attempt(attempt_dir: str | Path, report: JsonObject) -> JsonObject:
    attempt = Path(attempt_dir).resolve()
    empty = report.get('tile_status') == 'empty'
    if report.get('status') != 'completed' or report.get('tile_status') not in ('empty', 'completed'):
        raise ValueError('Attempt is not completed')
    names = ['climbs.db', 'gradients-ways.geojson'] + ([] if empty else ['gradients.pmtiles'])
    if not isinstance(report.get('artifacts'), dict) or set(report['artifacts']) != set(names):
        raise ValueError('Unexpected artifact inventory')
    for name in names:
        path = attempt / name
        if not path.is_file() or path.is_symlink() or path.resolve().parent != attempt:
            raise ValueError(f'Missing or aliased artifact: {name}')
    if hash_artifacts(attempt, names) != report['artifacts']:
        raise ValueError('Artifact hashes/sizes disagree')
    result: JsonObject = {
        **validate_database(attempt / 'climbs.db'),
        **validate_way_geojson(attempt / 'gradients-ways.geojson', attempt / 'climbs.db'),
    }
    if any(result[key] != report.get(key) for key in result) or empty != (result['hill_count'] == 0):
        raise ValueError('Report counts/tile status disagree')
    if empty:
        tiles = attempt / 'gradients.pmtiles'
        if tiles.is_symlink() or (tiles.exists() and (not tiles.is_file() or tiles.stat().st_size)):
            raise ValueError('Empty attempt must not contain PMTiles')
    else:
        checked = subprocess.run(
            [str(node_executable()), str(PACKAGE / 'validate_pmtiles.mjs'), str(attempt / 'gradients.pmtiles')],
            capture_output=True,
            text=True,
        )
        if checked.returncode:
            raise ValueError(f'PMTiles validation failed: {checked.stderr.strip()}')
        result['pmtiles'] = json.loads(checked.stdout)
    return result
