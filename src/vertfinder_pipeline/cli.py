import argparse
import json
import logging
import sqlite3
import subprocess
import sys
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path

from . import process

EXPECTED_ERRORS = (
    ValueError,
    RuntimeError,
    OSError,
    KeyboardInterrupt,
    subprocess.CalledProcessError,
    sqlite3.Error,
)


def _process(args: argparse.Namespace) -> None:
    process.run_process(
        args.osm_file,
        args.output_dir,
        elevation_source=args.elevation_source,
        elevation_cache=args.elevation_cache,
        bbox=args.bbox,
        min_prominence=args.min_prominence,
    )


def _tiles(args: argparse.Namespace) -> None:
    process.run_tiles(args.output_dir)


def _download_elevation(args: argparse.Namespace) -> None:
    process.download_elevation(tuple(args.bbox), source=args.elevation_source, cache_dir=args.elevation_cache)


def _places(args: argparse.Namespace) -> None:
    from .places import annotate_places

    if not args.db.is_file():
        raise ValueError(f'Database not found: {args.db}')
    for osm_file in args.osm_file:
        if not osm_file.is_file():
            raise ValueError(f'OSM file not found: {osm_file}')
    print(f'Annotating {args.db} with places …')
    total, placed = annotate_places(args.db, args.osm_file)
    print(f'    {placed:,} of {total:,} climbs placed')


def _acquire_sources(args: argparse.Namespace) -> None:
    from .osm_acquisition import acquire_manifest

    acquire_manifest(args.manifest)


def _prepare_extract(args: argparse.Namespace) -> None:
    from .osm_extract import prepare_osm_extract

    print(
        json.dumps(
            prepare_osm_extract(
                args.source,
                args.output,
                args.coverage,
                args.context_degrees,
                args.expected_timestamp,
                args.min_free_disk_gib,
                all_highways=args.all_highways,
            ),
            indent=2,
        )
    )


def _prepare_groups(args: argparse.Namespace) -> None:
    from .processing_groups import prepare_groups, run_audit_worker

    if args.worker_audit:
        run_audit_worker(args.worker_audit)
    else:
        print(json.dumps(prepare_groups(args.manifest), indent=2))


def _build_regions(args: argparse.Namespace) -> None:
    from .attempts import interrupt_handlers
    from .files import read_json
    from .regional_build import run_manifest, run_worker

    if args.worker:
        request = read_json(args.worker)
        with interrupt_handlers():
            run_worker(request['config'], request['region'], Path(request['attempt']))
    else:
        print(json.dumps(run_manifest(args.manifest), indent=2))


def _assemble_regions(args: argparse.Namespace) -> None:
    from .attempts import interrupt_handlers
    from .files import read_json
    from .regional_assembly import run_assembly, run_assembly_worker

    if args.worker:
        request = read_json(args.worker)
        with interrupt_handlers():
            run_assembly_worker(request['config'], Path(request['attempt']))
    else:
        print(json.dumps(run_assembly(args.manifest), indent=2))


def _elevation_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        '--elevation-source',
        choices=('viewfinder', 'copernicus'),
        default=process.DEFAULT_ELEVATION_SOURCE,
        help='Elevation source (default: Viewfinder Panoramas 1 arcsecond, bilinear)',
    )
    parser.add_argument(
        '--elevation-cache',
        type=Path,
        default=None,
        metavar='PATH',
        help='Tile cache (default: viewfinder_tiles or copernicus_tiles)',
    )


def _manifest_or_worker(parser: argparse.ArgumentParser, worker: str) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--manifest', type=Path)
    mode.add_argument(worker, type=Path, help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='vertfinder-pipeline', description='Find running climbs in OpenStreetMap and elevation data.'
    )
    parser.add_argument('--debug', action='store_true', help='Print full tracebacks for errors')
    commands = parser.add_subparsers(dest='command', required=True, metavar='COMMAND')

    def command(name: str, handler: Callable[[argparse.Namespace], None], help: str) -> argparse.ArgumentParser:
        subparser = commands.add_parser(name, help=help, description=help)
        subparser.set_defaults(handler=handler)
        return subparser

    find = command('process', _process, 'Find climbs in an OSM extract and write climbs.db')
    find.add_argument('--osm-file', type=Path, required=True, help='OSM extract to find climbs in')
    find.add_argument('--output-dir', type=Path, default=Path(), help='Directory for climbs.db (default: .)')
    _elevation_options(find)
    find.add_argument(
        '--bbox',
        type=float,
        nargs=4,
        metavar=('W', 'S', 'E', 'N'),
        help='Restrict to a bounding box, e.g. --bbox -2.7 51.3 -2.4 51.6',
    )
    find.add_argument(
        '--min-prominence',
        type=float,
        default=process.DEFAULT_MIN_PROMINENCE_M,
        metavar='M',
        help='Elevation change in metres that makes a reversal a new climb/descent (default: %(default)s)',
    )

    tiles = command('tiles', _tiles, 'Write gradients-ways.geojson from climbs.db for tippecanoe')
    tiles.add_argument('--output-dir', type=Path, default=Path(), help='Directory holding climbs.db (default: .)')

    download = command('download-elevation', _download_elevation, 'Prefetch elevation tiles for a bounding box')
    download.add_argument('--bbox', type=float, nargs=4, metavar=('W', 'S', 'E', 'N'), required=True)
    _elevation_options(download)

    places = command('places', _places, "Add each climb's nearest place, named area and route to climbs.db")
    places.add_argument('--db', type=Path, default=Path('climbs.db'))
    places.add_argument(
        '--osm-file',
        type=Path,
        action='append',
        required=True,
        help='OSM extract covering some of the climbs; repeat for multi-region databases',
    )

    acquire = command('acquire-sources', _acquire_sources, 'Download pinned, timestamp-verified OSM extracts')
    acquire.add_argument('--manifest', type=Path, required=True)

    extract = command('prepare-extract', _prepare_extract, 'Prepare a whole-way OSM extract from local sources')
    extract.add_argument('--source', action='append', required=True)
    extract.add_argument('--output', required=True)
    selection = extract.add_mutually_exclusive_group(required=True)
    selection.add_argument('--coverage')
    selection.add_argument('--all-highways', action='store_true')
    extract.add_argument('--expected-timestamp')
    extract.add_argument('--context-degrees', type=float)
    extract.add_argument('--min-free-disk-gib', type=float, default=30)

    groups = command('prepare-groups', _prepare_groups, 'Prepare graph-disjoint processing groups')
    _manifest_or_worker(groups, '--worker-audit')

    build = command('build-regions', _build_regions, 'Build verified regional climb databases and tiles')
    _manifest_or_worker(build, '--worker')

    assemble = command('assemble-regions', _assemble_regions, 'Assemble verified regional builds')
    _manifest_or_worker(assemble, '--worker')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s: %(message)s', stream=sys.stderr)
    try:
        args.handler(args)
    except (Exception, KeyboardInterrupt) as error:
        if args.debug or not isinstance(error, EXPECTED_ERRORS):
            traceback.print_exc()
            if not args.debug:
                print('This looks like a bug; please report it with the traceback above.', file=sys.stderr)
        else:
            print(f'{type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0
