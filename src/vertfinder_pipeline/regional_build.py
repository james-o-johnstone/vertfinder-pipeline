import fcntl
import hashlib
import importlib.metadata
import json
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any, cast

from .models import JsonObject

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parents[1]
SOURCE_FILES = [
    *sorted(path for path in PACKAGE.iterdir() if path.suffix in ('.py', '.json', '.mjs')),
    ROOT / 'package-lock.json',
]
BUILD_OPTIONS: JsonObject = {
    'min_dist_m': 200,
    'min_avg_grad': 5,
    'min_prominence_m': 5,
    'elevation_source': 'copernicus',
    'distribution': 'AWS GLO-30 2021',
    'sampling': 'bilinear',
    'tile_minzoom': 10,
    'tile_maxzoom': 16,
    'layer': 'gradients',
    'tippecanoe_threads': 1,
    'graph_backend': 'sqlite',
    'graph_batch_size': 4096,
    'sqlite_cache_kib': 32768,
    'elevation_batch_size': 262144,
    'terrain_cache_bytes': 2 * 1024**3,
}


def build_options(source: str = 'viewfinder') -> JsonObject:
    if source not in ('viewfinder', 'copernicus'):
        raise ValueError('Regional source must be viewfinder or copernicus')
    return {
        **BUILD_OPTIONS,
        'elevation_source': source,
        'distribution': 'Viewfinder Panoramas 1 arcsecond' if source == 'viewfinder' else 'AWS GLO-30 2021',
    }


def cli_command(*arguments: str) -> list[str]:
    return [sys.executable, '-m', 'vertfinder_pipeline', *arguments]


def read_json(path: str | Path) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> JsonObject:
        result: JsonObject = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ValueError(f'Nonfinite JSON value: {value}')

    try:
        return json.loads(Path(path).read_text(), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'Cannot read JSON {path}: {error}') from error


def _fields(value: object, required: set[str], optional: set[str], label: str) -> None:
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - optional:
        raise ValueError(f'Invalid fields in {label}; required: {sorted(required)}, optional: {sorted(optional)}')


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a nonempty string')
    return value


def _path(value: object, parent: Path) -> Path:
    return (parent / _text(value, 'path')).resolve()


def _finite(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(cast(float, value))


def validate_coverage(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError('Coverage must be GeoJSON Polygon/MultiPolygon')
    kind = value.get('type')
    if kind == 'FeatureCollection':
        features = value.get('features')
        if not isinstance(features, list) or not features:
            raise ValueError('Coverage FeatureCollection must be nonempty')
        for feature in features:
            if not isinstance(feature, dict) or feature.get('type') != 'Feature':
                raise ValueError('Coverage collection contains a non-Feature')
            validate_coverage(feature)
        return
    if kind == 'Feature':
        validate_coverage(value.get('geometry'))
        return
    if kind not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Coverage must contain Polygon/MultiPolygon geometry')
    polygons = [value.get('coordinates')] if kind == 'Polygon' else value.get('coordinates')
    if not isinstance(polygons, list) or not polygons:
        raise ValueError('Coverage polygons must be nonempty')
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            raise ValueError('Coverage polygon must contain rings')
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError('Coverage ring must be closed with at least four positions')
            for position in ring:
                if (
                    not isinstance(position, list)
                    or len(position) not in (2, 3)
                    or not all(_finite(number) for number in position)
                    or not -180 <= position[0] <= 180
                    or not -90 <= position[1] <= 90
                ):
                    raise ValueError('Coverage coordinate must be finite WGS84')


def load_manifest(manifest: str | Path) -> JsonObject:
    path = Path(manifest).resolve()
    config: JsonObject = read_json(path)
    _fields(
        config,
        {'version', 'output_root', 'elevation_cache', 'regions'},
        {'elevation_source', 'min_free_disk_gib', 'max_rss_gib'},
        'manifest',
    )
    if type(config['version']) is not int or config['version'] != 1:
        raise ValueError('Manifest version must be 1')
    config['elevation_source'] = config.get('elevation_source', 'viewfinder')
    build_options(config['elevation_source'])
    reserve = config.setdefault('min_free_disk_gib', 30)
    if not _finite(reserve) or reserve < 0:
        raise ValueError('min_free_disk_gib must be finite and nonnegative')
    budget = config.setdefault('max_rss_gib', 6)
    if not _finite(budget) or budget <= 0:
        raise ValueError('max_rss_gib must be finite and positive')
    output = _path(config['output_root'], path.parent)
    cache = _path(config['elevation_cache'], path.parent)
    if output.is_relative_to(cache) or cache.is_relative_to(output):
        raise ValueError('Output root and cache must be disjoint')
    if ROOT.is_relative_to(output):
        raise ValueError('Output root cannot contain the working tree')
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
    if any((ROOT / name).resolve().is_relative_to(output) for name in tracked if name):
        raise ValueError('Output root cannot contain tracked files')
    if any(file.resolve().is_relative_to(output) for file in SOURCE_FILES):
        raise ValueError('Output root cannot contain build implementation files')
    config.update(output_root=str(output), elevation_cache=str(cache))
    if not isinstance(config['regions'], list) or not config['regions']:
        raise ValueError('Manifest regions must be a nonempty list')
    seen: set[str] = set()
    for region in config['regions']:
        _fields(region, {'id', 'osm_file', 'provider', 'extract', 'snapshot'}, {'coverage', 'resume_from'}, 'region')
        identifier = _text(region['id'], 'region id')
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', identifier) or identifier in seen:
            raise ValueError(f'Invalid or duplicate region id: {identifier}')
        seen.add(identifier)
        for field in ('provider', 'extract', 'snapshot'):
            _text(region[field], field)
        for field in ('osm_file', 'coverage', 'resume_from'):
            if field not in region:
                continue
            source = _path(region[field], path.parent)
            if not source.is_file() or source.is_relative_to(output):
                raise ValueError(f'{field} must be an existing file outside output root: {source}')
            region[field] = str(source)
        if 'coverage' in region:
            validate_coverage(read_json(region['coverage']))
    if path.is_relative_to(output):
        raise ValueError('Manifest must be outside output root')
    return config


def hash_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint_region(config: JsonObject, region: JsonObject, tool_versions: JsonObject) -> str:
    record = {
        'config': {key: value for key, value in config.items() if key != 'regions'},
        'region': region,
        'versions': tool_versions,
        'options': build_options(config['elevation_source']),
        'input_hash': hash_file(region['osm_file']),
        'coverage_hash': hash_file(region['coverage']) if region.get('coverage') else None,
        'resume_hash': hash_file(region['resume_from']) if region.get('resume_from') else None,
        'implementation': {
            str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path): hash_file(path)
            if path.is_file()
            else None
            for path in SOURCE_FILES
        },
    }
    return hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    ).hexdigest()


def atomic_json(target: str | Path, value: object) -> None:
    path = Path(target)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.partial')
    try:
        with temporary.open('x') as out:
            json.dump(value, out, indent=2, sort_keys=True, allow_nan=False)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def tool_versions() -> JsonObject:
    versions = {'python': sys.version, 'python_executable': sys.executable}
    for name in ('osmium', 'numpy', 'rasterio', 'requests', 'tqdm'):
        versions[name] = importlib.metadata.version(name)
    for name in ('node', 'tippecanoe'):
        executable = shutil.which(name)
        if not executable:
            raise RuntimeError(f'Required executable is missing: {name}')
        result = subprocess.run(
            [executable, '--version'], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        versions[name] = result.stdout.strip()
        versions[f'{name}_path'] = str(Path(executable).resolve())
    versions['pmtiles'] = read_json(ROOT / 'node_modules/pmtiles/package.json')['version']
    return versions


def pipeline_signature(versions: Mapping[str, Any] | None = None) -> str:
    versions = versions if versions is not None else tool_versions()
    record = {
        'options': BUILD_OPTIONS,
        'code': {str(path.relative_to(ROOT)): hash_file(path) for path in SOURCE_FILES if path.suffix == '.py'},
        'dependencies': {
            name: versions.get(name) for name in ('python', 'osmium', 'numpy', 'rasterio', 'requests', 'tqdm')
        },
    }
    return hashlib.sha256(json.dumps(record, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _check_disk(config: Mapping[str, Any], path: str | Path) -> None:
    free = shutil.disk_usage(path).free
    required = config['min_free_disk_gib'] * 1024**3
    if free < required:
        raise RuntimeError(
            f'Insufficient free disk: {free / 1024**3:.1f} GiB; reserve {config["min_free_disk_gib"]} GiB'
        )


def _safe_directory(directory: str | Path, output_root: str | Path) -> Path:
    path, root = Path(directory), Path(output_root)
    if not path.is_relative_to(root):
        raise ValueError(f'Directory escapes output root: {path}')
    current = root
    for component in path.relative_to(root).parts:
        current /= component
        if current.is_symlink():
            raise ValueError(f'Symlink in output path: {current}')
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _interrupt_handlers() -> Iterator[None]:
    def interrupt(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f'Interrupted by signal {signum}')

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _run_child(
    command: list[str],
    attempt: Path,
    lock_fd: int,
    *,
    min_free_disk_gib: float = 0,
    max_rss_gib: float = 6,
    observations: dict[str, Any] | None = None,
) -> tuple[int, int]:
    from .build_resources import run_budgeted_child

    result = run_budgeted_child(
        command,
        attempt,
        attempt / 'build.log',
        lock_fd,
        min_free_disk_gib=min_free_disk_gib,
        max_rss_gib=max_rss_gib,
        observations=observations,
    )
    return int(result['exit_code']), int(result['peak_rss_bytes'])


def _worker_report(attempt: str | Path) -> JsonObject:
    try:
        report: object = read_json(Path(attempt) / 'report.json')
        if not isinstance(report, dict):
            raise ValueError(f'Expected worker report object, got {type(report).__name__}')
        tools_peak = report.get('tools_peak_rss_bytes', 0)
        if not _finite(tools_peak) or tools_peak < 0:
            report.update(tools_peak_rss_bytes=0, worker_report_error='Invalid child RSS measurement')
        return report
    except ValueError as error:
        return {'stage': 'starting', 'worker_report_error': str(error)}


def _cleanup_scratch(attempt: Path, database: str) -> None:
    for suffix in ('', '-journal', '-wal', '-shm'):
        (attempt / (database + suffix)).unlink(missing_ok=True)
    temporary = attempt / 'tile-tmp'
    if temporary.exists():
        shutil.rmtree(temporary)


def _finalize_scratch(attempt: Path, database: str, report: JsonObject) -> None:
    try:
        _cleanup_scratch(attempt, database)
        report['scratch_cleaned'] = True
    except OSError as error:
        report.update(scratch_cleaned=False, scratch_cleanup_error=str(error))
        print(f'{attempt}: scratch cleanup deferred: {error}', flush=True)
    atomic_json(attempt / 'report.json', report)


def run_worker(config: JsonObject, region: JsonObject, attempt_dir: str | Path) -> JsonObject:
    from . import process
    from .disk_chaining import build_chains
    from .disk_graph import GraphStore, extract_graph
    from .disk_pipeline import sample_graph_elevations, write_graph_climbs
    from .regional_artifacts import hash_artifacts, validate_attempt
    from .regional_resume import graph_source_hashes, restore_checkpoint, sampling_signature

    attempt = Path(attempt_dir)
    started = time.monotonic()
    versions = tool_versions()
    report: JsonObject = {
        'status': 'running',
        'stage': 'starting',
        'region': region,
        'worker_pid': os.getpid(),
        'build_kind': 'regional',
        'pipeline_signature': pipeline_signature(versions),
        'started_at': datetime.now(UTC).isoformat(),
        'timings_seconds': {},
        'fingerprint': fingerprint_region(config, region, versions),
        'versions': versions,
        'options': build_options(config.get('elevation_source', 'viewfinder')),
        'snapshot_status': 'unverified',
        'coverage_status': 'declared_unverified' if region.get('coverage') else 'not_declared',
        'production_ready': False,
        'scratch_cleaned': False,
    }
    report['inputs'] = {
        label: {'path': region[field], 'sha256': hash_file(region[field]), 'bytes': Path(region[field]).stat().st_size}
        for label, field in (('osm', 'osm_file'), ('coverage', 'coverage'))
        if field in region
    }
    report.update(graph_source_hashes=graph_source_hashes(), sampling_signature=sampling_signature())
    if region.get('resume_from'):
        report['inputs']['resume'] = {'path': region['resume_from'], 'sha256': hash_file(region['resume_from'])}

    def save() -> None:
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        factor = 1 if sys.platform == 'darwin' else 1024
        report['worker_peak_rss_bytes'] = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * factor)
        report['tools_peak_rss_bytes'] = int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * factor)
        atomic_json(attempt / 'report.json', report)

    def stage[T](name: str, operation: Callable[[], T]) -> T:
        report['stage'] = name
        print(f'{region["id"]}: {name}', flush=True)
        save()
        _check_disk(config, attempt)
        before = time.monotonic()
        result = operation()
        report['timings_seconds'][name] = round(time.monotonic() - before, 3)
        save()
        return result

    try:
        save()
        database = attempt / 'climbs.db'
        if region.get('resume_from'):
            report.update(
                stage(
                    'resume_graph',
                    lambda: restore_checkpoint(
                        region['resume_from'],
                        region,
                        attempt / 'graph.sqlite',
                        min_free_disk_gib=config['min_free_disk_gib'],
                        options=report['options'],
                    ),
                )
            )
        with GraphStore(
            attempt / 'graph.sqlite',
            batch_size=BUILD_OPTIONS['graph_batch_size'],
            min_free_disk_gib=config['min_free_disk_gib'],
        ) as store:
            if not region.get('resume_from'):
                report.update(stage('extract', lambda: extract_graph(region['osm_file'], store)))
                report.update(stage('join', lambda: build_chains(store)))
            report.update(
                stage(
                    'elevations',
                    lambda: sample_graph_elevations(
                        store,
                        config['elevation_cache'],
                        batch_size=BUILD_OPTIONS['elevation_batch_size'],
                        cache_bytes=BUILD_OPTIONS['terrain_cache_bytes'],
                        elevation_source=config['elevation_source'],
                    ),
                )
            )
            report.update(
                stage(
                    'database', lambda: write_graph_climbs(store, database, elevation_source=config['elevation_source'])
                )
            )
            report['spool_bytes'] = store.path.stat().st_size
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
        report['status'] = 'failed'
        report['error'] = f'{type(error).__name__}: {error}'
        save()
        raise


def _reusable(region_dir: Path, fingerprint: str) -> Path | None:
    from .regional_artifacts import validate_attempt

    pointer_path = region_dir / 'completed.json'
    if not pointer_path.is_file() or pointer_path.is_symlink():
        return None
    try:
        pointer = read_json(pointer_path)
        if pointer.get('fingerprint') != fingerprint:
            return None
        relative = Path(pointer['attempt'])
        if relative.is_absolute() or len(relative.parts) != 2 or relative.parts[0] != 'attempts':
            return None
        attempt = region_dir / relative
        if attempt.resolve() != attempt or not attempt.is_dir():
            return None
        report_path = attempt / 'report.json'
        if report_path.is_symlink():
            return None
        report = read_json(report_path)
        if report.get('fingerprint') != fingerprint:
            return None
        validate_attempt(attempt, report)
        return attempt
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return None


def _terrain_inputs_match(attempt: Path, cache_dir: str | Path) -> bool:
    try:
        report = read_json(attempt / 'report.json')
        for tile in report.get('elevation_inputs', []):
            name = tile['tile']
            if not isinstance(name, str) or Path(name).name != name:
                return False
            path = Path(cache_dir) / name
            if path.is_file() and hash_file(path) != tile['sha256']:
                return False
        return True
    except (ValueError, KeyError, TypeError, OSError):
        return False


def run_manifest(path: str | Path) -> JsonObject:
    from .regional_artifacts import validate_attempt

    config = load_manifest(path)
    output = Path(config['output_root'])
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / '.runner.lock'
    if lock_path.is_symlink():
        raise ValueError('Runner lock must not be a symlink')
    with lock_path.open('a') as lock, _interrupt_handlers():
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f'Another regional runner is active at {output}') from error
        versions = tool_versions()
        result: JsonObject = {'output_root': str(output), 'regions': []}
        for region in config['regions']:
            identifier = region['id']
            region_dir = _safe_directory(output / identifier, output)
            fingerprint = fingerprint_region(config, region, versions)
            reused = _reusable(region_dir, fingerprint)
            if reused and not _terrain_inputs_match(reused, config['elevation_cache']):
                reused = None
            if reused:
                print(f'{identifier}: reused {reused}', flush=True)
                result['regions'].append({'id': identifier, 'status': 'reused', 'attempt': str(reused)})
                continue
            _check_disk(config, output)
            attempts = _safe_directory(region_dir / 'attempts', output)
            attempt = attempts / uuid.uuid4().hex
            attempt.mkdir()
            request = attempt / 'worker-input.json'
            atomic_json(request, {'config': config, 'region': region, 'attempt': str(attempt)})
            command = cli_command('build-regions', '--worker', str(request))
            print(f'{identifier}: building {attempt}', flush=True)
            report: JsonObject | None = None
            observations: dict[str, Any] = {}
            try:
                code, rss = _run_child(
                    command,
                    attempt,
                    lock.fileno(),
                    min_free_disk_gib=config['min_free_disk_gib'],
                    max_rss_gib=config['max_rss_gib'],
                    observations=observations,
                )
                report = _worker_report(attempt)
                report.update(
                    observations, exit_code=code, peak_rss_bytes=max(rss, report.get('tools_peak_rss_bytes', 0))
                )
                if code or observations.get('stop_reason') or report.get('status') != 'completed':
                    raise RuntimeError(
                        f'{identifier} failed at {report.get("stage")} ({observations.get("stop_reason")}); '
                        f'see {attempt / "build.log"}'
                    )
                if (
                    report.get('fingerprint') != fingerprint
                    or fingerprint_region(config, region, tool_versions()) != fingerprint
                ):
                    raise RuntimeError('Inputs, implementation or tools changed during build')
                validate_attempt(attempt, report)
                atomic_json(attempt / 'report.json', report)
                atomic_json(
                    region_dir / 'completed.json',
                    {'attempt': str(attempt.relative_to(region_dir)), 'fingerprint': fingerprint},
                )
                result['regions'].append({'id': identifier, 'status': 'built', 'attempt': str(attempt)})
            except BaseException as error:
                if report is None:
                    report = _worker_report(attempt)
                report.update(observations, status='failed', error=f'{type(error).__name__}: {error}')
                report['peak_rss_bytes'] = max(report.get('peak_rss_bytes', 0), report.get('tools_peak_rss_bytes', 0))
                atomic_json(attempt / 'report.json', report)
                if isinstance(error, KeyboardInterrupt):
                    raise
                raise RuntimeError(f'Region {identifier} failed: {error}') from error
            _finalize_scratch(attempt, 'graph.sqlite', report)
        return result
