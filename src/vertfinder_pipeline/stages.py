"""Entry points for each workflow stage, called by the Snakemake rules as python -m vertfinder_pipeline.stages."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from .files import atomic_json, hash_file, read_json
from .models import JsonObject
from .options import BUILD_OPTIONS, build_options

EMPTY_FEATURE_COLLECTION = b'{"type":"FeatureCollection","features":[]'


def _timed(operation: Callable[[], JsonObject]) -> JsonObject:
    started = time.monotonic()
    result = operation()
    return {**result, 'elapsed_seconds': round(time.monotonic() - started, 3)}


def _check_snapshot(actual: str | None, snapshot: str | None, label: str) -> None:
    if snapshot is not None and actual != snapshot:
        raise ValueError(f'{label}OSM timestamp {actual} does not match snapshot {snapshot}')


def download(
    url: str,
    bytes_: int,
    md5: str,
    output: Path,
    *,
    snapshot: str | None = None,
    groups: Sequence[str] = (),
    min_free_disk_gib: float,
) -> JsonObject:
    from .osm_acquisition import acquire_source

    record = acquire_source({'url': url, 'bytes': bytes_, 'md5': md5}, output, min_free_disk_gib=min_free_disk_gib)
    try:
        _check_snapshot(record['osm_timestamp'], snapshot, f'{", ".join(groups)}: ' if groups else '')
    except ValueError:
        output.unlink()
        raise
    return record


def group_input(
    sources: Sequence[Path],
    output: Path,
    *,
    coverage: Path | None,
    context_degrees: float | None,
    snapshot: str | None,
    min_free_disk_gib: float,
) -> JsonObject:
    from .osm_extract import prepare_osm_extract

    return prepare_osm_extract(
        sources, output, coverage, context_degrees, snapshot, min_free_disk_gib, all_highways=coverage is None
    )


def audit(groups: Sequence[JsonObject], database: Path, *, min_free_disk_gib: float) -> JsonObject:
    from .source_ownership import audit_ownership

    return _timed(lambda: audit_ownership(groups, database, min_free_disk_gib))


def graph(osm_file: Path, graph_path: Path, *, snapshot: str | None = None, min_free_disk_gib: float) -> JsonObject:
    from .disk_chaining import build_chains
    from .disk_graph import GraphStore, extract_graph
    from .osm_acquisition import osm_timestamp_or_none

    def run() -> JsonObject:
        timestamp = osm_timestamp_or_none(osm_file)
        _check_snapshot(timestamp, snapshot, '')
        graph_path.unlink(missing_ok=True)
        osm: JsonObject = {
            'path': str(osm_file),
            'sha256': hash_file(osm_file),
            'bytes': osm_file.stat().st_size,
            'osm_timestamp': timestamp,
        }
        with GraphStore(
            graph_path, batch_size=BUILD_OPTIONS['graph_batch_size'], min_free_disk_gib=min_free_disk_gib
        ) as store:
            extracted = extract_graph(osm_file, store)
            joined = build_chains(store)
        return {**extracted, **joined, 'inputs': {'osm': osm}, 'spool_bytes': graph_path.stat().st_size}

    return _timed(run)


def elevations(
    graph_path: Path, heights: Path, *, elevation_source: str, cache_dir: Path, min_free_disk_gib: float
) -> JsonObject:
    from .disk_graph import GraphStore
    from .disk_pipeline import sample_graph_elevations

    def run() -> JsonObject:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with GraphStore(
            graph_path,
            batch_size=BUILD_OPTIONS['graph_batch_size'],
            min_free_disk_gib=min_free_disk_gib,
            readonly=True,
        ) as store:
            return sample_graph_elevations(
                store,
                heights,
                cache_dir,
                batch_size=BUILD_OPTIONS['elevation_batch_size'],
                cache_bytes=BUILD_OPTIONS['terrain_cache_bytes'],
                elevation_source=elevation_source,
            )

    return _timed(run)


def database(
    graph_path: Path, heights: Path, output: Path, *, elevation_source: str, min_free_disk_gib: float
) -> JsonObject:
    from .disk_graph import GraphStore
    from .disk_pipeline import write_graph_climbs

    def run() -> JsonObject:
        with GraphStore(
            graph_path,
            batch_size=BUILD_OPTIONS['graph_batch_size'],
            min_free_disk_gib=min_free_disk_gib,
            readonly=True,
            heights=heights,
        ) as store:
            return dict(
                write_graph_climbs(
                    store,
                    output,
                    elevation_source=elevation_source,
                    min_prominence_m=BUILD_OPTIONS['min_prominence_m'],
                )
            )

    return _timed(run)


def way_geojson(database: Path, output: Path) -> JsonObject:
    from .process import build_way_tiles_geojson

    return _timed(lambda: {'tile_features': build_way_tiles_geojson(database, output)})


def _has_features(geojson: Path) -> bool:
    with geojson.open('rb') as source:
        return source.read(len(EMPTY_FEATURE_COLLECTION)) != EMPTY_FEATURE_COLLECTION


def tile_command(tippecanoe: str, output: Path, temporary: Path, geojson: Path) -> list[str]:
    return [
        tippecanoe,
        '-o',
        str(output),
        '-Z10',
        '-z16',
        '--layer=gradients',
        f'--temporary-directory={temporary}',
        str(geojson),
    ]


def pmtiles(geojson: Path, output: Path) -> JsonObject:
    def run() -> JsonObject:
        output.unlink(missing_ok=True)
        if not _has_features(geojson):
            output.write_bytes(b'')
            return {'tile_status': 'empty'}
        tippecanoe = shutil.which('tippecanoe')
        if tippecanoe is None:
            raise RuntimeError('Required executable is missing: tippecanoe')
        with tempfile.TemporaryDirectory(prefix=f'.{output.name}-', dir=output.parent) as temporary:
            command = tile_command(tippecanoe, output, Path(temporary), geojson)
            subprocess.run(command, check=True, env={**os.environ, 'TIPPECANOE_MAX_THREADS': '1'})
        return {'tile_status': 'completed', 'tile_command': command}

    return _timed(run)


def merge(regions: Sequence[JsonObject], output: Path, staging: Path) -> JsonObject:
    from .regional_assembly import merge_databases

    return _timed(lambda: merge_databases(regions, output, staging))


def places(merged: Path, output: Path, osm_files: Sequence[Path], wikidata_cache: Path | None = None) -> JsonObject:
    def run() -> JsonObject:
        shutil.copyfile(merged, output)
        if not osm_files:
            return {'places': 'skipped'}
        from .hubs import build_hubs
        from .places import annotate_places

        climbs, placed = annotate_places(output, osm_files)
        record: JsonObject = {'places': 'annotated', 'climbs': climbs, 'placed': placed}
        if wikidata_cache is not None:
            record['hubs'] = build_hubs(output, osm_files, wikidata_cache)
        return record

    return _timed(run)


def report_options(elevation_sources: Sequence[str]) -> JsonObject:
    unique = sorted(set(elevation_sources))
    if len(unique) == 1:
        return build_options(unique[0])
    return {**BUILD_OPTIONS, 'elevation_source': 'mixed', 'distribution': 'mixed regional elevation sources'}


def report(
    directory: Path, records: Sequence[Path], output: Path, *, build_kind: str, options: JsonObject
) -> JsonObject:
    from .regional_artifacts import hash_artifacts, validate_attempt
    from .toolchain import tool_versions

    def run() -> JsonObject:
        result: JsonObject = {'timings_seconds': {}, 'resources': {}}
        for path in records:
            record = dict(read_json(path))
            result['timings_seconds'][path.stem] = record.pop('elapsed_seconds', None)
            if 'resources' in record:
                result['resources'][path.stem] = record.pop('resources')
            result.update(record)
        result['peak_rss_bytes'] = max(
            (usage.get('peak_rss_bytes', 0) for usage in result['resources'].values()), default=0
        )
        names = ['climbs.db', 'gradients-ways.geojson']
        if result.get('tile_status') == 'completed':
            names.append('gradients.pmtiles')
        result.update(
            build_kind=build_kind,
            options=options,
            versions=tool_versions(),
            status='completed',
            artifacts=hash_artifacts(directory, names),
        )
        result['checks'] = validate_attempt(directory, result)
        atomic_json(output, result)
        return {'status': 'completed'}

    return _timed(run)


def _pair(value: str) -> tuple[str, str]:
    identifier, _, path = value.partition('=')
    if not identifier or not path:
        raise argparse.ArgumentTypeError(f'Expected ID=PATH, got {value}')
    return identifier, path


def _group(value: str) -> JsonObject:
    parts = value.split('=')
    if len(parts) != 3 or not all(parts):
        raise argparse.ArgumentTypeError(f'Expected ID=PBF=SNAPSHOT or ID=PBF=-, got {value}')
    identifier, osm_file, snapshot = parts
    return {'id': identifier, 'osm_file': osm_file, 'snapshot': None if snapshot == '-' else snapshot}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m vertfinder_pipeline.stages')
    commands = parser.add_subparsers(dest='command', required=True)

    def command(name: str, handler: Callable[[argparse.Namespace], JsonObject]) -> argparse.ArgumentParser:
        subparser = commands.add_parser(name)
        subparser.set_defaults(handler=handler)
        subparser.add_argument('--record', type=Path, required=True)
        return subparser

    def disk(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument('--min-free-disk-gib', type=float, default=30)

    sub = command(
        'download',
        lambda a: download(
            a.url,
            a.bytes,
            a.md5,
            a.output,
            snapshot=a.snapshot,
            groups=a.group,
            min_free_disk_gib=a.min_free_disk_gib,
        ),
    )
    sub.add_argument('--snapshot')
    sub.add_argument('--group', action='append', default=[])
    sub.add_argument('--url', required=True)
    sub.add_argument('--bytes', type=int, required=True)
    sub.add_argument('--md5', required=True)
    sub.add_argument('--output', type=Path, required=True)
    disk(sub)

    sub = command(
        'group-input',
        lambda a: group_input(
            a.source,
            a.output,
            coverage=a.coverage,
            context_degrees=a.context_degrees,
            snapshot=a.snapshot,
            min_free_disk_gib=a.min_free_disk_gib,
        ),
    )
    sub.add_argument('--source', type=Path, action='append', required=True)
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--coverage', type=Path)
    sub.add_argument('--context-degrees', type=float)
    sub.add_argument('--snapshot')
    disk(sub)

    sub = command('audit', lambda a: audit(a.group, a.database, min_free_disk_gib=a.min_free_disk_gib))
    sub.add_argument('--group', type=_group, action='append', required=True)
    sub.add_argument('--database', type=Path, required=True)
    disk(sub)

    sub = command(
        'graph', lambda a: graph(a.osm_file, a.graph, snapshot=a.snapshot, min_free_disk_gib=a.min_free_disk_gib)
    )
    sub.add_argument('--osm-file', type=Path, required=True)
    sub.add_argument('--snapshot')
    sub.add_argument('--graph', type=Path, required=True)
    disk(sub)

    sub = command(
        'elevations',
        lambda a: elevations(
            a.graph,
            a.heights,
            elevation_source=a.elevation_source,
            cache_dir=a.cache_dir,
            min_free_disk_gib=a.min_free_disk_gib,
        ),
    )
    sub.add_argument('--graph', type=Path, required=True)
    sub.add_argument('--heights', type=Path, required=True)
    sub.add_argument('--elevation-source', choices=('viewfinder', 'copernicus'), required=True)
    sub.add_argument('--cache-dir', type=Path, required=True)
    disk(sub)

    sub = command(
        'database',
        lambda a: database(
            a.graph, a.heights, a.output, elevation_source=a.elevation_source, min_free_disk_gib=a.min_free_disk_gib
        ),
    )
    sub.add_argument('--graph', type=Path, required=True)
    sub.add_argument('--heights', type=Path, required=True)
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--elevation-source', choices=('viewfinder', 'copernicus'), required=True)
    disk(sub)

    sub = command('way-geojson', lambda a: way_geojson(a.database, a.output))
    sub.add_argument('--database', type=Path, required=True)
    sub.add_argument('--output', type=Path, required=True)

    sub = command('pmtiles', lambda a: pmtiles(a.geojson, a.output))
    sub.add_argument('--geojson', type=Path, required=True)
    sub.add_argument('--output', type=Path, required=True)

    sub = command(
        'merge',
        lambda a: merge([{'id': i, 'database': d} for i, d in a.region], a.output, a.staging),
    )
    sub.add_argument('--region', type=_pair, action='append', required=True)
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--staging', type=Path, required=True)

    sub = command('places', lambda a: places(a.merged, a.output, a.osm_file, a.wikidata_cache))
    sub.add_argument('--merged', type=Path, required=True)
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--osm-file', type=Path, action='append', default=[])
    sub.add_argument('--wikidata-cache', type=Path)

    sub = command(
        'report',
        lambda a: report(
            a.directory,
            a.input_record,
            a.output,
            build_kind=a.build_kind,
            options=report_options(a.elevation_source),
        ),
    )
    sub.add_argument('--directory', type=Path, required=True)
    sub.add_argument('--input-record', type=Path, action='append', required=True)
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--build-kind', choices=('regional', 'combined'), required=True)
    sub.add_argument('--elevation-source', choices=('viewfinder', 'copernicus'), action='append', required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from .cli import EXPECTED_ERRORS

    args = build_parser().parse_args(argv)
    try:
        record = args.handler(args)
    except EXPECTED_ERRORS as error:
        print(f'{args.command}: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    args.record.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(args.record, record)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
