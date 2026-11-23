import functools
import hashlib
import importlib.metadata
import json
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import osmium
from shapely.geometry import LineString, Point
from shapely.prepared import PreparedGeometry, prep

from .coverage_geometry import Geometry
from .files import (
    atomic_json,
    check_disk,
    exclusive_lock,
    hash_file,
    peak_rss_bytes,
    read_json,
    report_digest,
    validate_output_paths,
)
from .models import JsonObject
from .osm_acquisition import osm_timestamp
from .validation import is_finite, validate_coverage

type WayContent = tuple[int, tuple[int, ...], dict[str, str], list[tuple[float, float]]]


class _Order(osmium.SimpleHandler):
    def __init__(self, check_disk: Callable[[], None]) -> None:
        super().__init__()
        self.last_node = self.last_way = -1
        self.count = 0
        self.check_disk = check_disk

    def node(self, node: osmium.osm.Node) -> None:
        if node.id <= self.last_node:
            raise ValueError('Input nodes must be sorted with one version per ID')
        self.last_node = node.id
        self._counted()

    def way(self, way: osmium.osm.Way) -> None:
        if way.id <= self.last_way:
            raise ValueError('Input ways must be sorted with one version per ID')
        self.last_way = way.id
        self._counted()

    def _counted(self) -> None:
        self.count += 1
        if self.count % 100000 == 0:
            self.check_disk()


def _way_content(way: Any, with_coordinates: bool) -> WayContent:
    coordinates: list[tuple[float, float]] = []
    if with_coordinates:
        for node in way.nodes:
            if not node.location.valid():
                raise ValueError(f'Missing node reference {node.ref} in way {way.id}')
            coordinates.append((node.lon, node.lat))
    return (way.version, tuple(node.ref for node in way.nodes), dict(way.tags), coordinates)


def _copies(group: Sequence[Any]) -> list[Any]:
    return [item for item in group if item is not None]


def extract_fingerprint(
    source_hashes: dict[str, str], coverage: Any, context_degrees: float, timestamp: str, all_highways: bool = False
) -> str:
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


class _Recipe:
    """The validated inputs of one extract, rechecked before the result is published."""

    def __init__(
        self,
        source_paths: Sequence[str | Path],
        coverage: str | Path | JsonObject | None,
        context_degrees: float | None,
        all_highways: bool,
    ) -> None:
        if not source_paths or len(set(map(str, source_paths))) != len(source_paths):
            raise ValueError('Distinct local source paths are required')
        self.sources = sorted(Path(source).resolve() for source in source_paths)
        if len(set(self.sources)) != len(self.sources) or not all(source.is_file() for source in self.sources):
            raise ValueError('Distinct existing local sources are required')
        if type(all_highways) is not bool:
            raise ValueError('all_highways must be boolean')
        self.all_highways = all_highways
        self.coverage_path = Path(coverage).resolve() if isinstance(coverage, (str, Path)) else None
        self.coverage: Any = read_json(self.coverage_path) if self.coverage_path else coverage
        self.context_degrees = (0 if all_highways else 0.05) if context_degrees is None else context_degrees
        if all_highways:
            if coverage is not None or self.context_degrees != 0:
                raise ValueError('Raw merge cannot declare polygon coverage or a nonzero context')
        else:
            validate_coverage(self.coverage)
        if not is_finite(self.context_degrees) or self.context_degrees < 0:
            raise ValueError('Context and reserve must be finite and nonnegative')

    def inputs(self) -> list[Path]:
        return self.sources + ([self.coverage_path] if self.coverage_path else [])

    def source_hashes(self) -> dict[str, str]:
        return {str(source): hash_file(source) for source in self.sources}

    def fingerprint(self, hashes: dict[str, str], timestamp: str) -> str:
        return extract_fingerprint(hashes, self.coverage, self.context_degrees, timestamp, self.all_highways)

    def timestamps_match(self, timestamp: str) -> bool:
        return all(osm_timestamp(source) == timestamp for source in self.sources)

    def coverage_unchanged(self) -> bool:
        return not self.coverage_path or read_json(self.coverage_path) == self.coverage


def _reusable_report(
    recipe: _Recipe, output: Path, report_path: Path, hashes: dict[str, str], timestamp: str, fingerprint: str
) -> JsonObject:
    report: JsonObject = read_json(report_path)
    if (
        report.get('status') == 'completed'
        and report.get('fingerprint') == fingerprint
        and report.get('report_sha256') == report_digest(report)
        and report.get('sources') == hashes
        and report.get('osm_timestamp') == timestamp
        and report.get('coverage') == recipe.coverage
        and report.get('context_degrees') == recipe.context_degrees
        and report.get('output_sha256') == hash_file(output)
        and osm_timestamp(output) == timestamp
        and hashes == recipe.source_hashes()
        and recipe.timestamps_match(timestamp)
        and recipe.fingerprint(hashes, timestamp) == fingerprint
        and recipe.coverage_unchanged()
    ):
        return {**report, 'status': 'reused'}
    raise ValueError('Existing extract differs or is corrupt; choose a fresh output path')


def _select_ways(
    recipe: _Recipe,
    context_shape: 'PreparedGeometry[Any] | None',
    scratch: Path,
    pool: osmium.io.ThreadPool,
    check: Callable[[], None],
) -> tuple[set[int], set[int], int]:
    """Way IDs to keep, the node IDs they reference and how many duplicate source copies were merged."""
    selected: set[int] = set()
    references: set[int] = set()
    duplicates = 0
    processors: list[osmium.FileProcessor] = []
    locations: list[Any] = []
    for index, source in enumerate(recipe.sources):
        types = osmium.osm.WAY if recipe.all_highways else osmium.osm.NODE | osmium.osm.WAY
        processor = osmium.FileProcessor(str(source), types, thread_pool=pool)
        highways = osmium.filter.KeyFilter('highway')
        highways.enable_for(osmium.osm.WAY)
        processor.with_filter(highways)
        if not recipe.all_highways:
            cache = osmium.index.create_map(f'sparse_file_array,{scratch / (str(index) + ".idx")}')
            locations.append(cache)
            locator = osmium.NodeLocationsForWays(cache)
            locator.ignore_errors()
            processor.with_filter(locator)
        processor.with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        processor.with_filter(_Order(check))
        processors.append(processor)
    print(
        'extract: scanning raw highway references'
        if recipe.all_highways
        else 'extract: scanning whole-way geometries with disk-backed node locations',
        file=sys.stderr,
        flush=True,
    )
    for group in osmium.zip_processors(*processors):
        copies = _copies(group)
        way = copies[0]
        if not any(copy.tags.get('highway') for copy in copies):
            continue
        content = _way_content(way, not recipe.all_highways)
        if any(_way_content(copy, not recipe.all_highways) != content for copy in copies[1:]):
            raise ValueError(f'Conflicting source way {way.id}')
        include = recipe.all_highways
        if not recipe.all_highways and content[3]:
            coordinates = content[3]
            geometry = LineString(coordinates) if len(set(coordinates)) > 1 else Point(coordinates[0])
            include = context_shape is not None and context_shape.intersects(geometry)
        if include:
            selected.add(way.id)
            references.update(content[1])
            duplicates += len(copies) - 1
    return selected, references, duplicates


def _identity(item: Any, is_node: bool) -> tuple[Any, ...]:
    if is_node:
        return (item.version, item.location.lon, item.location.lat, dict(item.tags))
    return (item.version, tuple(node.ref for node in item.nodes), dict(item.tags))


def _write_selection(
    sources: Sequence[Path],
    output: Path,
    timestamp: str,
    nodes: set[int],
    ways: set[int],
    pool: osmium.io.ThreadPool,
    check: Callable[[], None],
) -> None:
    header = osmium.io.Header()
    header.set('osmosis_replication_timestamp', timestamp)
    with osmium.SimpleWriter(str(output), header=header, thread_pool=pool) as writer:
        for kind, wanted in ((osmium.osm.NODE, nodes), (osmium.osm.WAY, ways)):
            is_node = kind == osmium.osm.NODE
            processors = [
                osmium.FileProcessor(str(source), kind, thread_pool=pool)
                .with_filter(osmium.filter.IdFilter(wanted))
                .with_filter(_Order(check))
                for source in sources
            ]
            label = 'node' if is_node else 'way'
            for group in osmium.zip_processors(*processors):
                copies = _copies(group)
                item = copies[0]
                if item.id not in wanted:
                    continue
                if is_node and not item.location.valid():
                    raise ValueError(f'Invalid selected node reference {item.id}')
                if any(_identity(copy, is_node) != _identity(item, is_node) for copy in copies[1:]):
                    raise ValueError(f'Conflicting source {label} {item.id}')
                if is_node:
                    writer.add_node(item)
                else:
                    writer.add_way(item)
                wanted.remove(item.id)
            processors.clear()
            if wanted:
                raise ValueError(f'Missing selected references: {len(wanted)}')


def prepare_osm_extract(
    source_paths: Sequence[str | Path],
    output_path: str | Path,
    coverage: str | Path | JsonObject | None = None,
    context_degrees: float | None = None,
    expected_timestamp: str | None = None,
    min_free_disk_gib: float = 30,
    *,
    all_highways: bool = False,
) -> JsonObject:
    recipe = _Recipe(source_paths, coverage, context_degrees, all_highways)
    if not is_finite(min_free_disk_gib) or min_free_disk_gib < 0:
        raise ValueError('Context and reserve must be finite and nonnegative')
    output = Path(output_path).absolute()
    if output.suffix != '.pbf':
        raise ValueError('Output must be an .osm.pbf file')
    report_path = output.with_name(output.name + '.report.json')
    lock_path = output.with_name(output.name + '.lock')
    validate_output_paths(recipe.inputs(), [output, report_path, lock_path])
    if any(
        path.is_symlink() or (path.exists() and path.stat().st_nlink != 1) for path in (output, report_path, lock_path)
    ):
        raise ValueError('Outputs must be unaliased regular files')
    output.parent.mkdir(parents=True, exist_ok=True)
    product = None if all_highways else Geometry(recipe.coverage)
    if product is not None and (product.is_empty() or product.geometry.geom_type not in ('Polygon', 'MultiPolygon')):
        raise ValueError('Nonempty polygon coverage is required')
    with exclusive_lock(lock_path, 'Another OSM extraction is active'):
        timestamps = [osm_timestamp(source) for source in recipe.sources]
        timestamp = expected_timestamp or timestamps[0]
        if any(item != timestamp for item in timestamps):
            raise ValueError('Source OSM timestamp mismatch')
        started = time.monotonic()
        hashes = recipe.source_hashes()
        if not recipe.timestamps_match(timestamp):
            raise ValueError('Source OSM timestamp changed during verification')
        fingerprint = recipe.fingerprint(hashes, timestamp)
        if not recipe.coverage_unchanged():
            raise ValueError('Coverage changed during extraction')
        if output.exists():
            return _reusable_report(recipe, output, report_path, hashes, timestamp, fingerprint)
        if report_path.exists():
            raise ValueError('Existing report without extract; choose a fresh output path')
        check = functools.partial(check_disk, output.parent, min_free_disk_gib)
        check()
        pool = osmium.io.ThreadPool(4)
        with tempfile.TemporaryDirectory(prefix=f'.{output.stem}-', dir=output.parent) as directory:
            scratch = Path(directory)
            context_shape: PreparedGeometry[Any] | None = None
            if product is not None:
                context = product.buffer(recipe.context_degrees)
                if context.geometry.bounds[0] < -180 or context.geometry.bounds[2] > 180:
                    raise ValueError('Dateline-crossing context is not supported')
                context_shape = prep(context.geometry)
            selected, references, duplicates = _select_ways(recipe, context_shape, scratch, pool, check)
            selected_count, reference_count = len(selected), len(references)
            temporary = scratch / 'prepared.osm.pbf'
            print(
                f'extract: writing {selected_count:,} ways and {reference_count:,} referenced nodes',
                file=sys.stderr,
                flush=True,
            )
            _write_selection(
                recipe.sources,
                temporary,
                timestamp,
                references,
                selected,
                pool,
                check,
            )
            if hashes != recipe.source_hashes():
                raise ValueError('Source changed during extraction')
            if not recipe.timestamps_match(timestamp):
                raise ValueError('Source OSM timestamp changed during extraction')
            if not recipe.coverage_unchanged():
                raise ValueError('Coverage changed during extraction')
            if recipe.fingerprint(hashes, timestamp) != fingerprint:
                raise ValueError('Producer recipe changed during extraction')
            report: JsonObject = {
                'status': 'completed',
                'fingerprint': fingerprint,
                'sources': hashes,
                'osm_timestamp': timestamp,
                'coverage': recipe.coverage,
                'context_degrees': recipe.context_degrees,
                'selected_ways': selected_count,
                'written_nodes': reference_count,
                'duplicate_selected_ways': duplicates,
                'output_sha256': hash_file(temporary),
                'output_bytes': temporary.stat().st_size,
                'elapsed_seconds': round(time.monotonic() - started, 3),
                'peak_rss_bytes': peak_rss_bytes(),
                'selection_mode': 'all_highways' if all_highways else 'polygon_context',
                'selection': (
                    'All input highway ways and referenced nodes'
                    if all_highways
                    else 'Whole highway ways intersecting buffered coverage, including segment crossings'
                ),
                'coverage_status': 'not_declared' if all_highways else 'declared_not_certified',
                'boundary_chain_status': 'not_certified',
            }
            report['report_sha256'] = report_digest(report)
            check()
            temporary.replace(output)
            atomic_json(report_path, report)
            return report
