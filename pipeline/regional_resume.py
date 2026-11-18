from contextlib import closing
import ctypes
import errno
import hashlib
import inspect
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

from . import elevation_sources as elevation
from . import regional_build as rb


GRAPH_SOURCES = ('pipeline/process.py', 'pipeline/way_chaining.py', 'pipeline/disk_graph.py', 'pipeline/disk_chaining.py')
GRAPH_OPTIONS = ('min_dist_m', 'min_avg_grad', 'min_prominence_m', 'elevation_source',
                 'distribution', 'sampling', 'graph_backend', 'graph_batch_size', 'sqlite_cache_kib')


def graph_source_hashes():
    return {name: rb.hash_file(rb.ROOT / name) for name in GRAPH_SOURCES}


def sampling_signature():
    from . import viewfinder
    functions = {'_tile_path': elevation._tile_path, '_sample_copernicus': elevation._sample_copernicus,
                 'band_for': elevation._TileStore.band_for, 'sampler_sample': elevation.CopernicusSampler.sample,
                 **{name: getattr(elevation._TileStore, name) for name in ('metadata_for', 'resolve', 'local_sample', 'sample', 'path_for', 'download', 'validate')},
                 **{f'viewfinder_{name}': getattr(viewfinder.ViewfinderStore, name) for name in ('path_for', 'download', 'validate')}}
    return {'implementation': rb.hash_file(elevation.__file__),
            'viewfinder_implementation': rb.hash_file(viewfinder.__file__),
            **{name: hashlib.sha256(inspect.getsource(function).encode()).hexdigest() for name, function in functions.items()}}


def _sampling_provenance(record, report):
    current = sampling_signature()
    original = report.get('sampling_signature')
    if original == current:
        return
    if original is not None:
        raise ValueError('Checkpoint original sampling implementation changed')
    if record['source_hashes'].get('pipeline/elevation_sources.py') == current['implementation']:
        return
    transition = record.get('sampling_transition', {})
    if transition.get('kind') != 'cache-only-v1':
        raise ValueError('Legacy checkpoint requires pinned sampling equivalence evidence')
    old_path, evidence_path = Path(transition['checkpoint']), Path(transition['evidence'])
    if rb.hash_file(old_path) != transition['checkpoint_sha256']:
        raise ValueError('Sampling equivalence checkpoint digest changed')
    if rb.hash_file(evidence_path) != transition['evidence_sha256']:
        raise ValueError('Sampling equivalence evidence digest changed')
    old = rb.read_json(old_path)
    core = {name: value for name, value in current.items()
            if name not in ('implementation', 'band_for', 'sampler_sample')}
    if old.get('status') != 'ready' or old.get('sampling_signature') != core:
        raise ValueError('Legacy checkpoint interpolation math is incompatible')
    for field in ('attempt', 'source_hashes', 'graph_sha256', 'report_sha256', 'request_sha256',
                  'unique_nodes', 'valid_elevation_nodes', 'joined_ways'):
        if old.get(field) != record[field]:
            raise ValueError('Sampling equivalence refers to a different preserved graph')
    evidence = rb.read_json(evidence_path)
    if (evidence.get('matches_stored_finite_heights') is not True or evidence.get('nodes', 0) < 1
            or evidence.get('sampling_signature') != current
            or evidence.get('batch_size') != rb.BUILD_OPTIONS['elevation_batch_size']
            or evidence.get('cache_budget_bytes') != rb.BUILD_OPTIONS['terrain_cache_bytes']):
        raise ValueError('Missing exact-height sampling equivalence evidence')


def _compatible_report(report, region, expected_options=None):
    if report.get('status') != 'failed' or report.get('stage') != 'elevations':
        raise ValueError('Checkpoint must come from a stopped elevation-stage attempt')
    completed = {**report.get('resumed_timings_seconds', {}), **report.get('timings_seconds', {})}
    if any(stage not in completed for stage in ('extract', 'join')):
        raise ValueError('Checkpoint extraction and joining must be complete')
    expected = {key: value for key, value in region.items() if key != 'resume_from'}
    original = {key: value for key, value in report.get('region', {}).items() if key != 'resume_from'}
    if original != expected:
        raise ValueError('Checkpoint region does not match requested input')
    if report.get('inputs', {}).get('osm', {}).get('sha256') != rb.hash_file(region['osm_file']):
        raise ValueError('Checkpoint input digest changed')
    options = report.get('options', {})
    expected_options = expected_options or rb.build_options(options.get('elevation_source', 'copernicus'))
    if any(options.get(name) != expected_options[name] for name in GRAPH_OPTIONS):
        raise ValueError('Checkpoint graph options are incompatible')
    versions = rb.tool_versions()
    if any(report.get('versions', {}).get(name) != versions[name] for name in ('python', 'osmium', 'numpy', 'rasterio')):
        raise ValueError('Checkpoint numerical dependency versions changed')
    for field in ('input_ways', 'unique_nodes', 'joined_ways'):
        if type(report.get(field)) is not int or report[field] < 0:
            raise ValueError(f'Invalid checkpoint count: {field}')


def _graph_counts(graph):
    with closing(sqlite3.connect(f'{graph.as_uri()}?mode=ro', uri=True)) as db:
        db.execute('PRAGMA cache_size=-32768')
        nodes, heights = db.execute('SELECT count(*),count(elevation) FROM nodes').fetchone()
        chains = db.execute('SELECT count(*) FROM chains').fetchone()[0]
    return nodes, heights, chains


def capture_checkpoint(attempt, output, source_hashes=None):
    attempt, output = Path(attempt).resolve(), Path(output).resolve()
    report = rb.read_json(attempt / 'report.json')
    request = rb.read_json(attempt / 'worker-input.json')
    _compatible_report(report, request['region'])
    hashes = source_hashes if source_hashes is not None else report.get('graph_source_hashes', {})
    if any(hashes.get(name) != value for name, value in graph_source_hashes().items()):
        raise ValueError('Checkpoint extraction/join source hashes are incompatible')
    math_signature = report.get('sampling_signature')
    if math_signature is None and hashes.get('pipeline/elevation_sources.py') == rb.hash_file(rb.ROOT / 'pipeline/elevation_sources.py'):
        math_signature = sampling_signature()
    if math_signature != sampling_signature():
        raise ValueError('Cannot establish original checkpoint elevation math')
    graph = attempt / 'graph.sqlite'
    nodes, heights, chains = _graph_counts(graph)
    if nodes != report['unique_nodes'] or chains != report['joined_ways']:
        raise ValueError('Checkpoint graph counts disagree with completed stages')
    record = {'version': 1, 'status': 'ready', 'attempt': str(attempt), 'created_at': time.time(),
              'source_hashes': hashes, 'sampling_signature': math_signature,
              'unique_nodes': nodes, 'valid_elevation_nodes': heights, 'joined_ways': chains,
              'graph_sha256': rb.hash_file(graph), 'graph_bytes': graph.stat().st_size,
              'report_sha256': rb.hash_file(attempt / 'report.json'),
              'request_sha256': rb.hash_file(attempt / 'worker-input.json')}
    rb.atomic_json(output, record)
    return record


def validate_checkpoint(path, region, *, options=None):
    path = Path(path).resolve()
    record = rb.read_json(path)
    required = {'version', 'status', 'attempt', 'source_hashes', 'sampling_signature', 'unique_nodes',
                'valid_elevation_nodes', 'joined_ways', 'graph_sha256', 'graph_bytes', 'report_sha256', 'request_sha256'}
    if not isinstance(record, dict) or not required <= record.keys():
        raise ValueError('Invalid resume checkpoint descriptor')
    if type(record['version']) is not int or record['version'] != 1 or record['status'] != 'ready':
        raise ValueError('Checkpoint is not ready')
    attempt = Path(record['attempt']).resolve()
    graph = attempt / 'graph.sqlite'
    if graph.is_symlink() or not graph.is_file() or graph.stat().st_size != record['graph_bytes']:
        raise ValueError('Checkpoint graph file changed')
    for name, field in (('report.json', 'report_sha256'), ('worker-input.json', 'request_sha256')):
        if rb.hash_file(attempt / name) != record[field]:
            raise ValueError(f'Checkpoint {name} digest changed')
    if not isinstance(record['source_hashes'], dict) or any(
            record['source_hashes'].get(name) != value for name, value in graph_source_hashes().items()):
        raise ValueError('Checkpoint extraction/join source hashes changed')
    if record['sampling_signature'] != sampling_signature():
        raise ValueError('Checkpoint elevation math changed')
    report = rb.read_json(attempt / 'report.json')
    request = rb.read_json(attempt / 'worker-input.json')
    _sampling_provenance(record, report)
    _compatible_report(report, region, options)
    if request.get('region') != report['region']:
        raise ValueError('Checkpoint request and report disagree')
    if record['unique_nodes'] != report['unique_nodes'] or record['joined_ways'] != report['joined_ways']:
        raise ValueError('Checkpoint graph counts disagree with report')
    return record, report


def _copy_graph(source, destination, min_free_disk_gib):
    if sys.platform == 'darwin':
        library = ctypes.CDLL(None, use_errno=True)
        clone = library.clonefile
        clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
        clone.restype = ctypes.c_int
        if clone(os.fsencode(source), os.fsencode(destination), 0) == 0:
            return 'apfs_clone'
        error = ctypes.get_errno()
        if error not in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS, errno.EINVAL):
            raise OSError(error, os.strerror(error), str(destination))
    if shutil.disk_usage(destination.parent).free - source.stat().st_size < min_free_disk_gib * 1024 ** 3:
        raise RuntimeError('Insufficient free disk for an independent graph copy')
    shutil.copyfile(source, destination)
    return 'copy'


def restore_checkpoint(path, region, destination, *, min_free_disk_gib=30, options=None):
    record, report = validate_checkpoint(path, region, options=options)
    source = Path(record['attempt']) / 'graph.sqlite'
    destination = Path(destination)
    if destination.exists() or destination.is_symlink() or destination.resolve() == source.resolve():
        raise ValueError('Resume destination must be a new independent graph file')
    print(f'    resume: cloning preserved graph from {source}', flush=True)
    method = _copy_graph(source, destination, min_free_disk_gib)
    print('    resume: verifying cloned graph digest', flush=True)
    if rb.hash_file(destination) != record['graph_sha256']:
        raise ValueError('Restored graph digest does not match checkpoint')
    nodes, heights, chains = _graph_counts(destination.resolve())
    if (nodes, heights, chains) != (record['unique_nodes'], record['valid_elevation_nodes'], record['joined_ways']):
        raise ValueError('Restored graph counts changed')
    completed = {**report.get('resumed_timings_seconds', {}), **report.get('timings_seconds', {})}
    return {'resumed_from': str(Path(path).resolve()), 'resume_graph_sha256': record['graph_sha256'],
            'resume_source_attempt': record['attempt'], 'resume_copy_method': method,
            'reused_elevation_nodes_at_checkpoint': heights,
            'resumed_timings_seconds': {stage: completed[stage] for stage in ('extract', 'join')},
            **{field: report[field] for field in ('input_ways', 'unique_nodes', 'joined_ways')},
            **{field: report[field] for field in ('max_chain_nodes', 'max_endpoint_ports') if field in report}}
