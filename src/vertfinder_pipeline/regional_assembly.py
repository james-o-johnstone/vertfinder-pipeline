"""Merge regional climbs.db files into one, rejecting conflicting IDs and edges shared across regions."""

import itertools
import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from pathlib import Path

from . import process
from .files import validate_output_paths
from .models import JsonObject, StoredSegment
from .regional_artifacts import open_readonly_database, validate_database


def _edges(geometry: Iterable[StoredSegment]) -> Iterator[str]:
    for segment in geometry:
        for start, end in itertools.pairwise(segment['coords']):
            if start != end:
                endpoints = [tuple(float(value) if value != 0 else 0.0 for value in point) for point in (start, end)]
                yield json.dumps(sorted(endpoints), separators=(',', ':'))


def _stage_region(stage: sqlite3.Connection, region: str, database: str) -> int:
    count = 0
    with closing(open_readonly_database(database)) as source:
        has_evidence = source.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='climb_traffic_evidence'"
        ).fetchone()
        evidence_column = 'e.parts' if has_evidence else 'NULL'
        evidence_join = 'LEFT JOIN climb_traffic_evidence e USING(way_id)' if has_evidence else ''
        rows = source.execute(f"""SELECT c.way_id,c.name,c.highway,c.dist_m,c.avg_grad,c.pavement,
                                c.lat,c.lon,c.gap_dist_m,c.has_steps,g.geometry,{evidence_column}
                                FROM climbs c JOIN way_geometry g USING(way_id) {evidence_join}
                                ORDER BY c.way_id""")
        for row in rows:
            identifier = row[0]
            geometry = json.loads(row[10])
            content = json.dumps([*row[:10], geometry], sort_keys=True, separators=(',', ':'), allow_nan=False)
            evidence = json.loads(row[11]) if row[11] is not None else None
            previous = stage.execute('SELECT content, evidence FROM hills WHERE way_id=?', (identifier,)).fetchone()
            if previous and json.loads(previous[0]) != json.loads(content):
                raise ValueError(f'Hill ID conflict: {identifier} in region {region}')
            if previous and previous[1] is not None and evidence is not None and json.loads(previous[1]) != evidence:
                raise ValueError(f'Climb traffic evidence conflict: {identifier} in region {region}')
            for edge in _edges(geometry):
                conflict = stage.execute(
                    'SELECT way_id,region FROM edges WHERE edge=? AND way_id!=? AND region!=? LIMIT 1',
                    (edge, identifier, region),
                ).fetchone()
                if conflict:
                    raise ValueError(
                        f'Cross-region edge overlap: {region}/{identifier} and {conflict[1]}/{conflict[0]}'
                    )
                stage.execute('INSERT OR IGNORE INTO edges VALUES (?,?,?)', (edge, identifier, region))
            stage.execute(
                """INSERT INTO hills VALUES (?,?,?)
                   ON CONFLICT(way_id) DO UPDATE SET evidence = COALESCE(hills.evidence, excluded.evidence)""",
                (
                    identifier,
                    content,
                    json.dumps(evidence, sort_keys=True, separators=(',', ':')) if evidence else None,
                ),
            )
            stage.execute('INSERT INTO members VALUES (?,?)', (identifier, region))
            count += 1
    stage.commit()
    return count


def _duplicates(stage: sqlite3.Connection) -> list[JsonObject]:
    return [
        {
            'way_id': identifier,
            'regions': [
                row[0]
                for row in stage.execute('SELECT region FROM members WHERE way_id=? ORDER BY region', (identifier,))
            ],
        }
        for (identifier,) in stage.execute(
            'SELECT way_id FROM members GROUP BY way_id HAVING count(*)>1 ORDER BY way_id'
        )
    ]


def _write_merged(stage: sqlite3.Connection, output: Path) -> None:
    with closing(process.open_climbs_db(output)) as db:
        for content, evidence in stage.execute('SELECT content, evidence FROM hills ORDER BY way_id'):
            record = json.loads(content)
            inserted = db.execute('INSERT INTO climbs VALUES (?,?,?,?,?,?,?,?,?,?)', record[:10])
            db.execute(
                'INSERT INTO way_geometry VALUES (?,?)',
                (record[0], json.dumps(record[10], sort_keys=True, separators=(',', ':'))),
            )
            db.execute(
                'INSERT INTO climbs_rtree VALUES (?,?,?,?,?)',
                (inserted.lastrowid, record[6], record[6], record[7], record[7]),
            )
            if evidence is not None:
                db.execute('INSERT INTO climb_traffic_evidence VALUES (?,?)', (record[0], evidence))
        db.commit()


def merge_databases(inputs: Sequence[JsonObject], output_path: str | Path, staging_path: str | Path) -> JsonObject:
    from .dataset_metadata import merge_metadata, read_metadata, write_metadata

    output, staging = Path(output_path), Path(staging_path)
    validate_output_paths([item['database'] for item in inputs], [output, staging])
    for item in inputs:
        validate_database(item['database'])
    staging.unlink(missing_ok=True)
    with closing(sqlite3.connect(staging)) as stage:
        stage.executescript("""
            CREATE TABLE hills (way_id TEXT PRIMARY KEY, content TEXT NOT NULL, evidence TEXT);
            CREATE TABLE members (way_id TEXT, region TEXT, PRIMARY KEY(way_id,region));
            CREATE TABLE edges (edge TEXT, way_id TEXT, region TEXT, PRIMARY KEY(edge,way_id,region));
        """)
        counts = {
            item['id']: _stage_region(stage, item['id'], item['database'])
            for item in sorted(inputs, key=lambda value: value['id'])
        }
        duplicates = _duplicates(stage)
        _write_merged(stage, output)
    provenance = merge_metadata([read_metadata(item['database']) for item in inputs])
    write_metadata(
        output, provenance['elevationSources'], core_model=provenance['coreModel'], complete=provenance['complete']
    )
    result = validate_database(output)
    return {
        **result,
        'input_hills': counts,
        'duplicate_copies': sum(counts.values()) - result['hill_count'],
        'duplicates': duplicates,
    }
