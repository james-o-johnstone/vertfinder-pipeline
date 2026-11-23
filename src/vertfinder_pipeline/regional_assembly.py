import fcntl
import hashlib
import itertools
import json
import os
import re
import resource
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from . import process
from . import regional_build as rb
from .models import JsonObject, StoredSegment
from .regional_artifacts import _database, hash_artifacts, validate_attempt, validate_database


def _edges(geometry: Iterable[StoredSegment]) -> Iterator[str]:
    for segment in geometry:
        for start, end in itertools.pairwise(segment['coords']):
            if start != end:
                endpoints = [tuple(float(value) if value != 0 else 0.0 for value in point) for point in (start, end)]
                yield json.dumps(sorted(endpoints), separators=(',', ':'))


def merge_databases(inputs: Sequence[JsonObject], output_path: str | Path, staging_path: str | Path) -> JsonObject:
    from .dataset_metadata import merge_metadata, read_metadata, write_metadata

    output, staging = Path(output_path), Path(staging_path)
    process._validate_output_paths([item['database'] for item in inputs], [output, staging])
    for item in inputs:
        validate_database(item['database'])
    staging.unlink(missing_ok=True)
    with closing(sqlite3.connect(staging)) as stage:
        stage.executescript("""
            CREATE TABLE hills (way_id TEXT PRIMARY KEY, content TEXT NOT NULL);
            CREATE TABLE members (way_id TEXT, region TEXT, PRIMARY KEY(way_id,region));
            CREATE TABLE edges (edge TEXT, way_id TEXT, region TEXT, PRIMARY KEY(edge,way_id,region));
        """)
        counts: dict[str, int] = {}
        for item in sorted(inputs, key=lambda value: value['id']):
            region = item['id']
            counts[region] = 0
            with closing(_database(item['database'])) as source:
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
                            """SELECT way_id,region FROM edges
                                                   WHERE edge=? AND way_id!=? AND region!=? LIMIT 1""",
                            (edge, identifier, region),
                        ).fetchone()
                        if conflict:
                            raise ValueError(
                                f'Cross-region edge overlap: {region}/{identifier} and {conflict[1]}/{conflict[0]}'
                            )
                        stage.execute('INSERT OR IGNORE INTO edges VALUES (?,?,?)', (edge, identifier, region))
                    stage.execute('INSERT OR IGNORE INTO hills VALUES (?,?)', (identifier, content))
                    stage.execute('INSERT INTO members VALUES (?,?)', (identifier, region))
                    counts[region] += 1
            stage.commit()
        duplicates = [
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


def load_assembly_manifest(manifest: str | Path) -> JsonObject:
    path = Path(manifest).resolve()
    config: JsonObject = rb.read_json(path)
    rb._fields(config, {'version', 'output_root', 'regions'}, {'min_free_disk_gib', 'max_rss_gib'}, 'assembly manifest')
    if type(config['version']) is not int or config['version'] != 1:
        raise ValueError('Assembly manifest version must be 1')
    reserve = config.setdefault('min_free_disk_gib', 30)
    if not rb._finite(reserve) or reserve < 0:
        raise ValueError('Disk reserve must be finite and nonnegative')
    budget = config.setdefault('max_rss_gib', 6)
    if not rb._finite(budget) or budget <= 0:
        raise ValueError('max_rss_gib must be finite and positive')
    output = rb._path(config['output_root'], path.parent)
    if rb.ROOT.is_relative_to(output) or path.is_relative_to(output):
        raise ValueError('Output root contains working tree or manifest')
    protected = list(rb.SOURCE_FILES) + [
        rb.ROOT / name
        for name in subprocess.check_output(['git', 'ls-files', '-z'], cwd=rb.ROOT).decode().split('\0')
        if name
    ]
    if any(file.resolve().is_relative_to(output) for file in protected):
        raise ValueError('Output root contains implementation/tracked files')
    regions = config['regions']
    if not isinstance(regions, list) or not regions:
        raise ValueError('Assembly requires a nonempty region list')
    seen: set[str] = set()
    signature = rb.pipeline_signature()
    for region in regions:
        rb._fields(region, {'id', 'report'}, set(), 'assembly region')
        identifier = rb._text(region['id'], 'region id')
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', identifier) or identifier in seen:
            raise ValueError('Invalid or duplicate assembly region id')
        seen.add(identifier)
        report_path = rb._path(region['report'], path.parent)
        if report_path.parent.is_relative_to(output) or output.is_relative_to(report_path.parent):
            raise ValueError('Assembly output and source attempt must be disjoint')
        report = rb.read_json(report_path)
        if (
            not isinstance(report, dict)
            or report.get('build_kind') != 'regional'
            or report.get('region', {}).get('id') != identifier
            or report.get('options') not in [rb.build_options(source) for source in ('copernicus', 'viewfinder')]
            or report.get('pipeline_signature') != signature
            or not isinstance(report.get('fingerprint'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', report['fingerprint'])
        ):
            raise ValueError(f'Incompatible regional report: {report_path}')
        validate_attempt(report_path.parent, report)
        region['report'] = str(report_path)
    config['regions'] = sorted(regions, key=lambda region: region['id'])
    config['output_root'] = str(output)
    return config


def _fingerprint(config: JsonObject, versions: JsonObject) -> str:
    content = {
        'config': config,
        'versions': versions,
        'reports': {region['id']: rb.hash_file(region['report']) for region in config['regions']},
        'implementation': {str(path): rb.hash_file(path) if path.is_file() else None for path in rb.SOURCE_FILES},
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def run_assembly_worker(config: JsonObject, attempt_dir: str | Path) -> JsonObject:
    attempt = Path(attempt_dir)
    started = time.monotonic()
    versions = rb.tool_versions()
    sources = [
        {
            'id': region['id'],
            'report': region['report'],
            'report_sha256': rb.hash_file(region['report']),
            'fingerprint': rb.read_json(region['report'])['fingerprint'],
            'snapshot_status': rb.read_json(region['report']).get('snapshot_status', 'unverified'),
            'coverage_status': rb.read_json(region['report']).get('coverage_status', 'not_declared'),
        }
        for region in config['regions']
    ]
    elevation_sources = {rb.read_json(region['report'])['options']['elevation_source'] for region in config['regions']}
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
        'timings_seconds': {},
        'production_ready': False,
    }

    def save() -> None:
        factor = 1 if sys.platform == 'darwin' else 1024
        report.update(
            elapsed_seconds=round(time.monotonic() - started, 3),
            worker_peak_rss_bytes=int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * factor),
            tools_peak_rss_bytes=int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * factor),
        )
        rb.atomic_json(attempt / 'report.json', report)

    def stage[T](name: str, operation: Callable[[], T]) -> T:
        report['stage'] = name
        save()
        rb._check_disk(config, attempt)
        before = time.monotonic()
        result = operation()
        report['timings_seconds'][name] = round(time.monotonic() - before, 3)
        return result

    try:
        database = attempt / 'climbs.db'
        inputs = [
            {'id': region['id'], 'database': str(Path(region['report']).parent / 'climbs.db')}
            for region in config['regions']
        ]
        report.update(stage('merge', lambda: merge_databases(inputs, database, attempt / 'staging.db')))
        geojson = attempt / 'gradients-ways.geojson'
        report['tile_features'] = stage('way_geojson', lambda: process.build_way_tiles_geojson(database, geojson))
        if report['hill_count']:
            temporary = attempt / 'tile-tmp'
            temporary.mkdir()
            command = [
                versions['tippecanoe_path'],
                '-o',
                str(attempt / 'gradients.pmtiles'),
                '-Z10',
                '-z16',
                '--layer=gradients',
                f'--temporary-directory={temporary}',
                str(geojson),
            ]
            report['tile_command'] = command
            stage(
                'pmtiles',
                lambda: subprocess.run(command, check=True, env={**os.environ, 'TIPPECANOE_MAX_THREADS': '1'}),
            )
            report['tile_status'] = 'completed'
        else:
            report['tile_status'] = 'empty'
        report['artifacts'] = hash_artifacts(
            attempt, ['climbs.db', 'gradients-ways.geojson'] + (['gradients.pmtiles'] if report['hill_count'] else [])
        )
        report['status'] = 'completed'
        report['checks'] = stage('validation', lambda: validate_attempt(attempt, report))
        report['stage'] = 'completed'
        save()
        return report
    except BaseException as error:
        report.update(status='failed', error=f'{type(error).__name__}: {error}')
        save()
        raise


def run_assembly(path: str | Path) -> JsonObject:
    config = load_assembly_manifest(path)
    output = Path(config['output_root'])
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / '.runner.lock'
    if lock_path.is_symlink():
        raise ValueError('Assembly lock must not be a symlink')
    with lock_path.open('a') as lock, rb._interrupt_handlers():
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another assembly is active') from error
        combined = rb._safe_directory(output / 'combined', output)
        fingerprint = _fingerprint(config, rb.tool_versions())
        reused = rb._reusable(combined, fingerprint)
        if reused:
            final_config = load_assembly_manifest(path)
            if _fingerprint(final_config, rb.tool_versions()) != fingerprint:
                raise RuntimeError('Assembly inputs/code/tools changed during reuse validation')
            return {'status': 'reused', 'attempt': str(reused)}
        rb._check_disk(config, output)
        attempts = rb._safe_directory(combined / 'attempts', output)
        attempt = attempts / uuid.uuid4().hex
        attempt.mkdir()
        request = attempt / 'worker-input.json'
        rb.atomic_json(request, {'config': config, 'attempt': str(attempt)})
        report: JsonObject | None = None
        observations: dict[str, Any] = {}
        try:
            code, rss = rb._run_child(
                rb.cli_command('assemble-regions', '--worker', str(request)),
                attempt,
                lock.fileno(),
                min_free_disk_gib=config['min_free_disk_gib'],
                max_rss_gib=config['max_rss_gib'],
                observations=observations,
            )
            report = rb._worker_report(attempt)
            report.update(observations, exit_code=code, peak_rss_bytes=max(rss, report.get('tools_peak_rss_bytes', 0)))
            if code or observations.get('stop_reason') or report.get('status') != 'completed':
                raise RuntimeError(f'Assembly failed at {report.get("stage")}; see {attempt / "build.log"}')
            final_config = load_assembly_manifest(path)
            if (
                report.get('fingerprint') != fingerprint
                or _fingerprint(final_config, rb.tool_versions()) != fingerprint
            ):
                raise RuntimeError('Assembly inputs/code/tools changed during processing')
            validate_attempt(attempt, report)
            rb.atomic_json(attempt / 'report.json', report)
            rb.atomic_json(
                combined / 'completed.json', {'attempt': str(attempt.relative_to(combined)), 'fingerprint': fingerprint}
            )
        except BaseException as error:
            if report is None:
                report = rb._worker_report(attempt)
            report.update(observations, status='failed', error=f'{type(error).__name__}: {error}')
            report['peak_rss_bytes'] = max(report.get('peak_rss_bytes', 0), report.get('tools_peak_rss_bytes', 0))
            rb.atomic_json(attempt / 'report.json', report)
            if isinstance(error, KeyboardInterrupt):
                raise
            raise RuntimeError(f'Assembly failed: {error}') from error
        rb._finalize_scratch(attempt, 'staging.db', report)
        return {'status': 'built', 'attempt': str(attempt)}
