import functools
import hashlib
import itertools
import json
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from pathlib import Path

from . import attempts, process
from . import regional_build as rb
from .files import atomic_json, check_disk, exclusive_lock, hash_file, read_json, safe_directory, validate_output_paths
from .models import JsonObject, StoredSegment
from .regional_artifacts import open_readonly_database, validate_attempt, validate_database
from .toolchain import tool_versions
from .validation import (
    apply_resource_limits,
    is_identifier,
    nonempty_text,
    require_fields,
    require_version,
    resolve_path,
)


def _edges(geometry: Iterable[StoredSegment]) -> Iterator[str]:
    for segment in geometry:
        for start, end in itertools.pairwise(segment['coords']):
            if start != end:
                endpoints = [tuple(float(value) if value != 0 else 0.0 for value in point) for point in (start, end)]
                yield json.dumps(sorted(endpoints), separators=(',', ':'))


def _stage_region(stage: sqlite3.Connection, region: str, database: str) -> int:
    count = 0
    with closing(open_readonly_database(database)) as source:
        rows = source.execute("""SELECT c.way_id,c.name,c.highway,c.dist_m,c.avg_grad,c.pavement,
                                c.lat,c.lon,c.gap_dist_m,c.has_steps,g.geometry
                                FROM climbs c JOIN way_geometry g USING(way_id)
                                ORDER BY c.way_id""")
        for row in rows:
            identifier = row[0]
            geometry = json.loads(row[10])
            content = json.dumps([*row[:10], geometry], sort_keys=True, separators=(',', ':'), allow_nan=False)
            previous = stage.execute('SELECT content FROM hills WHERE way_id=?', (identifier,)).fetchone()
            if previous and json.loads(previous[0]) != json.loads(content):
                raise ValueError(f'Hill ID conflict: {identifier} in region {region}')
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
            stage.execute('INSERT OR IGNORE INTO hills VALUES (?,?)', (identifier, content))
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
        for (content,) in stage.execute('SELECT content FROM hills ORDER BY way_id'):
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
            CREATE TABLE hills (way_id TEXT PRIMARY KEY, content TEXT NOT NULL);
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


def _check_regional_report(report: object, identifier: str, signature: str, path: Path) -> None:
    if (
        not isinstance(report, dict)
        or report.get('build_kind') != 'regional'
        or report.get('region', {}).get('id') != identifier
        or report.get('options') not in [rb.build_options(source) for source in ('copernicus', 'viewfinder')]
        or report.get('pipeline_signature') != signature
        or not isinstance(report.get('fingerprint'), str)
        or not re.fullmatch(r'[a-f0-9]{64}', report['fingerprint'])
    ):
        raise ValueError(f'Incompatible regional report: {path}')
    validate_attempt(path.parent, report)


def load_assembly_manifest(manifest: str | Path) -> JsonObject:
    path = Path(manifest).resolve()
    config: JsonObject = read_json(path)
    require_fields(
        config, {'version', 'output_root', 'regions'}, {'min_free_disk_gib', 'max_rss_gib'}, 'assembly manifest'
    )
    require_version(config, 'Assembly manifest')
    apply_resource_limits(config)
    output = resolve_path(config['output_root'], path.parent)
    if path.is_relative_to(output):
        raise ValueError('Output root contains the manifest')
    rb.reject_output_over_checkout(output)
    regions = config['regions']
    if not isinstance(regions, list) or not regions:
        raise ValueError('Assembly requires a nonempty region list')
    seen: set[str] = set()
    signature = rb.pipeline_signature()
    for region in regions:
        require_fields(region, {'id', 'report'}, set(), 'assembly region')
        identifier = nonempty_text(region['id'], 'region id')
        if not is_identifier(identifier) or identifier in seen:
            raise ValueError('Invalid or duplicate assembly region id')
        seen.add(identifier)
        report_path = resolve_path(region['report'], path.parent)
        if report_path.parent.is_relative_to(output) or output.is_relative_to(report_path.parent):
            raise ValueError('Assembly output and source attempt must be disjoint')
        _check_regional_report(read_json(report_path), identifier, signature, report_path)
        region['report'] = str(report_path)
    config['regions'] = sorted(regions, key=lambda region: region['id'])
    config['output_root'] = str(output)
    return config


def _fingerprint(config: JsonObject, versions: JsonObject) -> str:
    content = {
        'config': config,
        'versions': versions,
        'reports': {region['id']: hash_file(region['report']) for region in config['regions']},
        'implementation': {str(path): hash_file(path) if path.is_file() else None for path in rb.SOURCE_FILES},
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def run_assembly_worker(config: JsonObject, attempt_dir: str | Path) -> JsonObject:
    attempt = Path(attempt_dir)
    versions = tool_versions()
    sources = []
    elevation_sources = set()
    for region in config['regions']:
        source = read_json(region['report'])
        elevation_sources.add(source['options']['elevation_source'])
        sources.append(
            {
                'id': region['id'],
                'report': region['report'],
                'report_sha256': hash_file(region['report']),
                'fingerprint': source['fingerprint'],
                'snapshot_status': source.get('snapshot_status', 'unverified'),
                'coverage_status': source.get('coverage_status', 'not_declared'),
            }
        )
    options = (
        rb.build_options(next(iter(elevation_sources)))
        if len(elevation_sources) == 1
        else {**rb.BUILD_OPTIONS, 'elevation_source': 'mixed', 'distribution': 'mixed regional elevation sources'}
    )
    report: JsonObject = {
        'status': 'running',
        'stage': 'starting',
        'build_kind': 'combined',
        'sources': sources,
        'options': options,
        'pipeline_signature': rb.pipeline_signature(versions),
        'fingerprint': _fingerprint(config, versions),
        'versions': versions,
        'worker_pid': os.getpid(),
        'production_ready': False,
    }
    recorder = attempts.AttemptRecorder(
        attempt, report, label='combined', min_free_disk_gib=config['min_free_disk_gib']
    )
    try:
        inputs = [
            {'id': region['id'], 'database': str(Path(region['report']).parent / 'climbs.db')}
            for region in config['regions']
        ]
        report.update(
            recorder.stage('merge', lambda: merge_databases(inputs, attempt / 'climbs.db', attempt / 'staging.db'))
        )
        return attempts.complete_attempt(recorder, versions['tippecanoe_path'])
    except BaseException as error:
        recorder.fail(error)
        raise


def _assembly_unchanged(path: str | Path, fingerprint: str) -> bool:
    return _fingerprint(load_assembly_manifest(path), tool_versions()) == fingerprint


def run_assembly(path: str | Path) -> JsonObject:
    config = load_assembly_manifest(path)
    output = Path(config['output_root'])
    output.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(output / '.runner.lock', 'Another assembly is active') as lock, attempts.interrupt_handlers():
        combined = safe_directory(output / 'combined', output)
        fingerprint = _fingerprint(config, tool_versions())
        reused = attempts.reusable_attempt(combined, fingerprint)
        if reused:
            if not _assembly_unchanged(path, fingerprint):
                raise RuntimeError('Assembly inputs/code/tools changed during reuse validation')
            return {'status': 'reused', 'attempt': str(reused)}
        check_disk(output, config['min_free_disk_gib'])
        attempt = attempts.new_attempt(combined, output)
        request = attempt / 'worker-input.json'
        atomic_json(request, {'config': config, 'attempt': str(attempt)})
        attempts.supervise_attempt(
            rb.cli_command('assemble-regions', '--worker', str(request)),
            attempt,
            lock.fileno(),
            config,
            fingerprint=fingerprint,
            still_current=functools.partial(_assembly_unchanged, path, fingerprint),
            label='Assembly',
            changed_message='Assembly inputs/code/tools changed during processing',
            scratch='staging.db',
        )
        return {'status': 'built', 'attempt': str(attempt)}
