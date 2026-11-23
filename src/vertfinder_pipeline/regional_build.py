import functools
import hashlib
import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import attempts, process
from .files import atomic_json, check_disk, exclusive_lock, hash_file, read_json, safe_directory
from .models import JsonObject
from .toolchain import PACKAGE, ROOT, require_checkout, tool_versions, tracked_files
from .validation import (
    apply_resource_limits,
    is_identifier,
    nonempty_text,
    require_fields,
    require_version,
    resolve_path,
    validate_coverage,
)

SOURCE_FILES = [
    *sorted(path for path in PACKAGE.iterdir() if path.suffix in ('.py', '.json', '.mjs')),
    ROOT / 'package-lock.json',
]
BUILD_OPTIONS: JsonObject = {
    'min_dist_m': process.CLIMB_MIN_DIST_M,
    'min_avg_grad': process.CLIMB_MIN_GRAD,
    'min_prominence_m': process.DEFAULT_MIN_PROMINENCE_M,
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


def reject_output_over_checkout(output: Path, inputs: Iterable[Path] = ()) -> None:
    if ROOT.is_relative_to(output):
        raise ValueError('Output root cannot contain the working tree')
    if any(path.resolve().is_relative_to(output) for path in [*SOURCE_FILES, *tracked_files(), *inputs]):
        raise ValueError('Output root cannot contain tracked, implementation or input files')


def load_manifest(manifest: str | Path) -> JsonObject:
    require_checkout()
    path = Path(manifest).resolve()
    config: JsonObject = read_json(path)
    require_fields(
        config,
        {'version', 'output_root', 'elevation_cache', 'regions'},
        {'elevation_source', 'min_free_disk_gib', 'max_rss_gib'},
        'manifest',
    )
    require_version(config, 'Manifest')
    config['elevation_source'] = config.get('elevation_source', 'viewfinder')
    build_options(config['elevation_source'])
    apply_resource_limits(config)
    output = resolve_path(config['output_root'], path.parent)
    cache = resolve_path(config['elevation_cache'], path.parent)
    if output.is_relative_to(cache) or cache.is_relative_to(output):
        raise ValueError('Output root and cache must be disjoint')
    reject_output_over_checkout(output)
    config.update(output_root=str(output), elevation_cache=str(cache))
    if not isinstance(config['regions'], list) or not config['regions']:
        raise ValueError('Manifest regions must be a nonempty list')
    seen: set[str] = set()
    for region in config['regions']:
        require_fields(
            region, {'id', 'osm_file', 'provider', 'extract', 'snapshot'}, {'coverage', 'resume_from'}, 'region'
        )
        identifier = nonempty_text(region['id'], 'region id')
        if not is_identifier(identifier) or identifier in seen:
            raise ValueError(f'Invalid or duplicate region id: {identifier}')
        seen.add(identifier)
        for field in ('provider', 'extract', 'snapshot'):
            nonempty_text(region[field], field)
        for field in ('osm_file', 'coverage', 'resume_from'):
            if field not in region:
                continue
            source = resolve_path(region[field], path.parent)
            if not source.is_file() or source.is_relative_to(output):
                raise ValueError(f'{field} must be an existing file outside output root: {source}')
            region[field] = str(source)
        if 'coverage' in region:
            validate_coverage(read_json(region['coverage']))
    if path.is_relative_to(output):
        raise ValueError('Manifest must be outside output root')
    return config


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


def run_worker(config: JsonObject, region: JsonObject, attempt_dir: str | Path) -> JsonObject:
    from .disk_chaining import build_chains
    from .disk_graph import GraphStore, extract_graph
    from .disk_pipeline import sample_graph_elevations, write_graph_climbs
    from .regional_resume import graph_source_hashes, restore_checkpoint, sampling_signature

    attempt = Path(attempt_dir)
    versions = tool_versions()
    report: JsonObject = {
        'status': 'running',
        'stage': 'starting',
        'region': region,
        'worker_pid': os.getpid(),
        'build_kind': 'regional',
        'pipeline_signature': pipeline_signature(versions),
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
    recorder = attempts.AttemptRecorder(
        attempt, report, label=region['id'], min_free_disk_gib=config['min_free_disk_gib']
    )
    stage = recorder.stage
    try:
        recorder.save()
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
                    'database',
                    lambda: write_graph_climbs(
                        store,
                        attempt / 'climbs.db',
                        elevation_source=config['elevation_source'],
                        min_prominence_m=BUILD_OPTIONS['min_prominence_m'],
                    ),
                )
            )
            report['spool_bytes'] = store.path.stat().st_size
        return attempts.complete_attempt(recorder, versions['tippecanoe_path'])
    except BaseException as error:
        recorder.fail(error)
        raise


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


def _region_unchanged(config: JsonObject, region: JsonObject, fingerprint: str) -> bool:
    return fingerprint_region(config, region, tool_versions()) == fingerprint


def run_manifest(path: str | Path) -> JsonObject:
    config = load_manifest(path)
    output = Path(config['output_root'])
    output.mkdir(parents=True, exist_ok=True)
    with (
        exclusive_lock(output / '.runner.lock', f'Another regional runner is active at {output}') as lock,
        attempts.interrupt_handlers(),
    ):
        versions = tool_versions()
        result: JsonObject = {'output_root': str(output), 'regions': []}
        for region in config['regions']:
            identifier = region['id']
            region_dir = safe_directory(output / identifier, output)
            fingerprint = fingerprint_region(config, region, versions)
            reused = attempts.reusable_attempt(region_dir, fingerprint)
            if reused and _terrain_inputs_match(reused, config['elevation_cache']):
                print(f'{identifier}: reused {reused}', flush=True)
                result['regions'].append({'id': identifier, 'status': 'reused', 'attempt': str(reused)})
                continue
            check_disk(output, config['min_free_disk_gib'])
            attempt = attempts.new_attempt(region_dir, output)
            request = attempt / 'worker-input.json'
            atomic_json(request, {'config': config, 'region': region, 'attempt': str(attempt)})
            print(f'{identifier}: building {attempt}', flush=True)
            attempts.supervise_attempt(
                cli_command('build-regions', '--worker', str(request)),
                attempt,
                lock.fileno(),
                config,
                fingerprint=fingerprint,
                still_current=functools.partial(_region_unchanged, config, region, fingerprint),
                label=f'Region {identifier}',
                changed_message='Inputs, implementation or tools changed during build',
                scratch='graph.sqlite',
            )
            result['regions'].append({'id': identifier, 'status': 'built', 'attempt': str(attempt)})
        return result
