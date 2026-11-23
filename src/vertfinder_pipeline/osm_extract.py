import fcntl
import functools
import hashlib
import importlib.metadata
import json
import resource
import sys
import tempfile
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path

import osmium
from shapely.geometry import LineString, Point
from shapely.prepared import prep

from . import process
from .coverage_geometry import Geometry
from .osm_acquisition import osm_timestamp
from .regional_build import _check_disk, _finite, atomic_json, hash_file, read_json, validate_coverage


class _Order(osmium.SimpleHandler):
    def __init__(self, check_disk):
        super().__init__()
        self.last_node = self.last_way = -1
        self.count = 0
        self.check_disk = check_disk

    def node(self, node):
        if node.id <= self.last_node:
            raise ValueError('Input nodes must be sorted with one version per ID')
        self.last_node = node.id
        self.count += 1
        if self.count % 100000 == 0:
            self.check_disk()

    def way(self, way):
        if way.id <= self.last_way:
            raise ValueError('Input ways must be sorted with one version per ID')
        self.last_way = way.id
        self.count += 1
        if self.count % 100000 == 0:
            self.check_disk()


def _way_content(way):
    coordinates = []
    for node in way.nodes:
        if not node.location.valid():
            raise ValueError(f'Missing node reference {node.ref} in way {way.id}')
        coordinates.append((node.lon, node.lat))
    return (way.version, tuple(node.ref for node in way.nodes), dict(way.tags), coordinates)


def _copies(group):
    return [item for item in group if item is not None]


def _report_digest(report):
    stable = {key: value for key, value in report.items() if key not in ('report_sha256', 'status')}
    return hashlib.sha256(json.dumps(stable, sort_keys=True, allow_nan=False).encode()).hexdigest()


def extract_fingerprint(source_hashes, coverage, context_degrees, timestamp, all_highways=False):
    configuration = {
        'source_sha256': source_hashes,
        'coverage': coverage,
        'context_degrees': context_degrees,
        'all_highways': all_highways,
        'osm_timestamp': timestamp,
        'python': sys.version,
        'versions': {name: importlib.metadata.version(name) for name in ('osmium', 'shapely')},
        'code': {
            name: hash_file(Path(__file__).with_name(name))
            for name in ('osm_extract.py', 'coverage_geometry.py', 'osm_acquisition.py')
        },
    }
    return hashlib.sha256(json.dumps(configuration, sort_keys=True, allow_nan=False).encode()).hexdigest()


def prepare_osm_extract(
    sources,
    output,
    coverage=None,
    context_degrees=None,
    expected_timestamp=None,
    min_free_disk_gib=30,
    *,
    all_highways=False,
):
    if not sources or len(set(map(str, sources))) != len(sources):
        raise ValueError('Distinct local source paths are required')
    sources = sorted(Path(source).resolve() for source in sources)
    if len(set(sources)) != len(sources) or not all(source.is_file() for source in sources):
        raise ValueError('Distinct existing local sources are required')
    output = Path(output).absolute()
    coverage_path = Path(coverage).resolve() if isinstance(coverage, (str, Path)) else None
    value = read_json(coverage_path) if coverage_path else coverage
    if type(all_highways) is not bool:
        raise ValueError('all_highways must be boolean')
    context_degrees = (0 if all_highways else 0.05) if context_degrees is None else context_degrees
    if all_highways:
        if coverage is not None or context_degrees != 0:
            raise ValueError('Raw merge cannot declare polygon coverage or a nonzero context')
    else:
        validate_coverage(value)
    if not _finite(context_degrees) or context_degrees < 0 or not _finite(min_free_disk_gib) or min_free_disk_gib < 0:
        raise ValueError('Context and reserve must be finite and nonnegative')
    if output.suffix != '.pbf':
        raise ValueError('Output must be an .osm.pbf file')
    report_path = output.with_name(output.name + '.report.json')
    lock_path = output.with_name(output.name + '.lock')
    process._validate_output_paths(
        sources + ([coverage_path] if coverage_path else []), [output, report_path, lock_path]
    )
    if any(
        path.is_symlink() or (path.exists() and path.stat().st_nlink != 1) for path in (output, report_path, lock_path)
    ):
        raise ValueError('Outputs must be unaliased regular files')
    output.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a') as lock, nullcontext() if all_highways else Geometry(value) as product:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another OSM extraction is active') from error
        if product is not None and (
            product.is_empty() or product._geometry.geom_type not in ('Polygon', 'MultiPolygon')
        ):
            raise ValueError('Nonempty polygon coverage is required')
        timestamps = [osm_timestamp(source) for source in sources]
        timestamp = expected_timestamp or timestamps[0]
        if any(item != timestamp for item in timestamps):
            raise ValueError('Source OSM timestamp mismatch')
        started = time.monotonic()
        hashes = {str(source): hash_file(source) for source in sources}
        if any(osm_timestamp(source) != timestamp for source in sources):
            raise ValueError('Source OSM timestamp changed during verification')
        fingerprint = extract_fingerprint(hashes, value, context_degrees, timestamp, all_highways)
        if coverage_path and read_json(coverage_path) != value:
            raise ValueError('Coverage changed during extraction')
        if output.exists():
            report = read_json(report_path)
            if (
                report.get('status') == 'completed'
                and report.get('fingerprint') == fingerprint
                and report.get('report_sha256') == _report_digest(report)
                and report.get('sources') == hashes
                and report.get('osm_timestamp') == timestamp
                and report.get('coverage') == value
                and report.get('context_degrees') == context_degrees
                and report.get('output_sha256') == hash_file(output)
                and osm_timestamp(output) == timestamp
                and hashes == {str(source): hash_file(source) for source in sources}
                and all(osm_timestamp(source) == timestamp for source in sources)
                and extract_fingerprint(hashes, value, context_degrees, timestamp, all_highways) == fingerprint
                and (not coverage_path or read_json(coverage_path) == value)
            ):
                return {**report, 'status': 'reused'}
            raise ValueError('Existing extract differs or is corrupt; choose a fresh output path')
        if report_path.exists():
            raise ValueError('Existing report without extract; choose a fresh output path')
        config = {'min_free_disk_gib': min_free_disk_gib}
        check_disk = functools.partial(_check_disk, config, output.parent)
        check_disk()
        selected, references = set(), set()
        duplicate_selected = 0
        pool = osmium.io.ThreadPool(4)
        with (
            tempfile.TemporaryDirectory(prefix=f'.{output.stem}-', dir=output.parent) as directory,
            ExitStack() as stack,
        ):
            scratch = Path(directory)
            context_shape = None
            if product is not None:
                context = stack.enter_context(product.buffer(context_degrees))
                if context._geometry.bounds[0] < -180 or context._geometry.bounds[2] > 180:
                    raise ValueError('Dateline-crossing context is not supported')
                context_shape = prep(context._geometry)
            processors = []
            locations = []
            for index, source in enumerate(sources):
                types = osmium.osm.WAY if all_highways else osmium.osm.NODE | osmium.osm.WAY
                processor = osmium.FileProcessor(str(source), types, thread_pool=pool)
                processor.with_filter(osmium.filter.KeyFilter('highway').enable_for(osmium.osm.WAY))
                if not all_highways:
                    cache = osmium.index.create_map(f'sparse_file_array,{scratch / (str(index) + ".idx")}')
                    locations.append(cache)
                    locator = osmium.NodeLocationsForWays(cache)
                    locator.ignore_errors()
                    processor.with_filter(locator)
                processor.with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
                processor.with_filter(_Order(check_disk))
                processors.append(processor)
            print(
                'extract: scanning raw highway references'
                if all_highways
                else 'extract: scanning whole-way geometries with disk-backed node locations',
                file=sys.stderr,
                flush=True,
            )
            for group in osmium.zip_processors(*processors):
                copies = _copies(group)
                way = copies[0]
                if not any(copy.tags.get('highway') for copy in copies):
                    continue
                content = (
                    (way.version, tuple(node.ref for node in way.nodes), dict(way.tags))
                    if all_highways
                    else _way_content(way)
                )
                if any(
                    (
                        (copy.version, tuple(node.ref for node in copy.nodes), dict(copy.tags))
                        if all_highways
                        else _way_content(copy)
                    )
                    != content
                    for copy in copies[1:]
                ):
                    raise ValueError(f'Conflicting source way {way.id}')
                include = all_highways
                if not all_highways and content[3]:
                    coordinates = content[3]
                    geometry = LineString(coordinates) if len(set(coordinates)) > 1 else Point(coordinates[0])
                    include = context_shape.intersects(geometry)
                if include:
                    selected.add(way.id)
                    references.update(content[1])
                    duplicate_selected += len(copies) - 1
            selected_count, reference_count = len(selected), len(references)
            processors.clear()
            locations.clear()
            header = osmium.io.Header()
            header.set('osmosis_replication_timestamp', timestamp)
            temporary = scratch / 'prepared.osm.pbf'
            print(
                f'extract: writing {selected_count:,} ways and {reference_count:,} referenced nodes',
                file=sys.stderr,
                flush=True,
            )
            with osmium.SimpleWriter(str(temporary), header=header, thread_pool=pool) as writer:
                for kind in (osmium.osm.NODE, osmium.osm.WAY):
                    wanted = references if kind == osmium.osm.NODE else selected
                    processors = [
                        osmium.FileProcessor(str(source), kind, thread_pool=pool)
                        .with_filter(osmium.filter.IdFilter(wanted))
                        .with_filter(_Order(check_disk))
                        for source in sources
                    ]
                    for group in osmium.zip_processors(*processors):
                        copies = _copies(group)
                        item = copies[0]
                        if item.id not in wanted:
                            continue
                        if kind == osmium.osm.NODE:
                            if not item.location.valid():
                                raise ValueError(f'Invalid selected node reference {item.id}')
                            if len(copies) > 1:
                                content = (item.version, item.location.lon, item.location.lat, dict(item.tags))
                                if any(
                                    (copy.version, copy.location.lon, copy.location.lat, dict(copy.tags)) != content
                                    for copy in copies[1:]
                                ):
                                    raise ValueError(f'Conflicting source node {item.id}')
                            writer.add_node(item)
                        else:
                            if len(copies) > 1:
                                identity = (item.version, tuple(node.ref for node in item.nodes), dict(item.tags))
                                if any(
                                    (copy.version, tuple(node.ref for node in copy.nodes), dict(copy.tags)) != identity
                                    for copy in copies[1:]
                                ):
                                    raise ValueError(f'Conflicting source way {item.id}')
                            writer.add_way(item)
                        wanted.remove(item.id)
                    processors.clear()
                    if wanted:
                        raise ValueError(f'Missing selected references: {len(wanted)}')
            if hashes != {str(source): hash_file(source) for source in sources}:
                raise ValueError('Source changed during extraction')
            if any(osm_timestamp(source) != timestamp for source in sources):
                raise ValueError('Source OSM timestamp changed during extraction')
            if coverage_path and read_json(coverage_path) != value:
                raise ValueError('Coverage changed during extraction')
            if extract_fingerprint(hashes, value, context_degrees, timestamp, all_highways) != fingerprint:
                raise ValueError('Producer recipe changed during extraction')
            report = {
                'status': 'completed',
                'fingerprint': fingerprint,
                'sources': hashes,
                'osm_timestamp': timestamp,
                'coverage': value,
                'context_degrees': context_degrees,
                'selected_ways': selected_count,
                'written_nodes': reference_count,
                'duplicate_selected_ways': duplicate_selected,
                'output_sha256': hash_file(temporary),
                'output_bytes': temporary.stat().st_size,
                'elapsed_seconds': round(time.monotonic() - started, 3),
                'peak_rss_bytes': int(
                    resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
                ),
                'selection_mode': 'all_highways' if all_highways else 'polygon_context',
                'selection': (
                    'All input highway ways and referenced nodes'
                    if all_highways
                    else 'Whole highway ways intersecting buffered coverage, including segment crossings'
                ),
                'coverage_status': 'not_declared' if all_highways else 'declared_not_certified',
                'boundary_chain_status': 'not_certified',
            }
            report['report_sha256'] = _report_digest(report)
            check_disk()
            temporary.replace(output)
            atomic_json(report_path, report)
            return report
