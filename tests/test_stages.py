import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

import osmium

from tests.test_elevation_sources import write_tile
from tests.test_osm_extract import TIMESTAMP, write_pbf
from vertfinder_pipeline import stages
from vertfinder_pipeline.files import hash_file
from vertfinder_pipeline.options import build_options
from vertfinder_pipeline.regional_artifacts import validate_attempt


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


CLIMB_NODES = {1: (51.5, -2.7), 2: (51.5, -2.696), 3: (51.5, -2.692)}


def write_region(path, offset=0, empty=False, timestamp=TIMESTAMP, place=None):
    nodes = {identifier + offset: (lat + offset / 1000, lon) for identifier, (lat, lon) in CLIMB_NODES.items()}
    refs = sorted(nodes)
    ways = [] if empty else [(101 + offset, refs, {'highway': 'path'})]
    header = osmium.io.Header()
    if timestamp is not None:
        header.set('osmosis_replication_timestamp', timestamp)
    with osmium.SimpleWriter(str(path), header=header) as writer:
        for identifier, (lat, lon) in sorted(nodes.items()):
            writer.add_node(osmium.osm.mutable.Node(id=identifier, version=1, location=(lon, lat)))
        if place is not None:
            writer.add_node(
                osmium.osm.mutable.Node(
                    id=900 + offset, version=1, location=(-2.69, 51.501), tags={'place': 'village', 'name': place}
                )
            )
        for identifier, references, tags in ways:
            writer.add_way(osmium.osm.mutable.Way(id=identifier, version=1, nodes=references, tags=tags))
    return path


def run(*argv):
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        code = stages.main([str(value) for value in argv])
    if code:
        raise AssertionError(f'stages {argv[0]} exited {code}')


class StagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        write_tile(self.cache, values=((0, 30000), (0, 30000)))

    def region(self, name, osm_file):
        directory = self.root / name
        records = directory / 'stages'
        records.mkdir(parents=True)
        graph, heights = directory / 'graph.sqlite', directory / 'heights.sqlite'
        disk = ('--min-free-disk-gib', 0)
        run('graph', '--osm-file', osm_file, '--graph', graph, *disk, '--record', records / 'graph.json')
        run(
            'elevations',
            '--graph',
            graph,
            '--heights',
            heights,
            '--elevation-source',
            'copernicus',
            '--cache-dir',
            self.cache,
            *disk,
            '--record',
            records / 'elevations.json',
        )
        run(
            'database',
            '--graph',
            graph,
            '--heights',
            heights,
            '--output',
            directory / 'climbs.db',
            '--elevation-source',
            'copernicus',
            *disk,
            '--record',
            records / 'database.json',
        )
        self.tiles(directory)
        run(
            'report',
            '--directory',
            directory,
            *[
                item
                for name in ('graph', 'elevations', 'database', 'way_geojson', 'pmtiles')
                for item in ('--input-record', records / f'{name}.json')
            ],
            '--output',
            directory / 'report.json',
            '--build-kind',
            'regional',
            '--elevation-source',
            'copernicus',
            '--record',
            records / 'report.json',
        )
        return directory, json.loads((directory / 'report.json').read_text())

    def tiles(self, directory):
        records = directory / 'stages'
        run(
            'way-geojson',
            '--database',
            directory / 'climbs.db',
            '--output',
            directory / 'gradients-ways.geojson',
            '--record',
            records / 'way_geojson.json',
        )
        run(
            'pmtiles',
            '--geojson',
            directory / 'gradients-ways.geojson',
            '--output',
            directory / 'gradients.pmtiles',
            '--record',
            records / 'pmtiles.json',
        )

    def test_region_stages_produce_validated_report(self):
        _, report = self.region('solo', write_region(self.root / 'solo.osm.pbf'))
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['tile_status'], 'completed')
        self.assertEqual(report['hill_count'], 1)
        self.assertEqual(set(report['artifacts']), {'climbs.db', 'gradients-ways.geojson', 'gradients.pmtiles'})
        self.assertIn('pmtiles', report['checks'])
        self.assertEqual(report['build_kind'], 'regional')
        self.assertEqual(report['options'], build_options('copernicus'))
        self.assertEqual(report['inputs']['osm']['osm_timestamp'], TIMESTAMP)
        self.assertEqual(report['elevation_inputs'][0]['source'], 'copernicus')
        self.assertIn('elevations', report['timings_seconds'])

    def test_empty_region_writes_zero_byte_tiles_and_empty_status(self):
        directory, report = self.region('empty', write_region(self.root / 'empty.osm.pbf', empty=True))
        self.assertEqual(report['tile_status'], 'empty')
        self.assertEqual(report['hill_count'], 0)
        self.assertEqual((directory / 'gradients.pmtiles').stat().st_size, 0)
        self.assertEqual(set(report['artifacts']), {'climbs.db', 'gradients-ways.geojson'})

    def test_places_copy_leaves_merged_database_unchanged(self):
        source = write_region(self.root / 'placed.osm.pbf', place='Westbury')
        directory, _ = self.region('placed', source)
        merged = directory / 'climbs.db'
        before = hash_file(merged)
        output = self.root / 'placed-out.db'
        run('places', '--merged', merged, '--output', output, '--osm-file', source, '--record', self.root / 'p.json')
        self.assertEqual(hash_file(merged), before)
        with closing(sqlite3.connect(output)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM climb_places').fetchone()[0], 1)
        self.assertEqual(json.loads((self.root / 'p.json').read_text())['placed'], 1)

    def test_places_with_wikidata_cache_writes_hubs(self):
        source = write_region(self.root / 'hubbed.osm.pbf', place='Westbury')
        directory, _ = self.region('hubbed', source)
        output = self.root / 'hubbed-out.db'
        run(
            'places',
            '--merged',
            directory / 'climbs.db',
            '--output',
            output,
            '--osm-file',
            source,
            '--wikidata-cache',
            self.root / 'wikidata.json',
            '--record',
            self.root / 'p.json',
        )
        self.assertEqual(json.loads((self.root / 'p.json').read_text())['hubs'], 0)
        with closing(sqlite3.connect(output)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM hubs').fetchone()[0], 0)

    def test_places_without_osm_files_only_copies(self):
        directory, _ = self.region('plain', write_region(self.root / 'plain.osm.pbf'))
        output = self.root / 'plain-out.db'
        run('places', '--merged', directory / 'climbs.db', '--output', output, '--record', self.root / 'p.json')
        self.assertEqual(hash_file(output), hash_file(directory / 'climbs.db'))

    def test_merge_and_report_keep_deploy_contract(self):
        first_source = write_region(self.root / 'first.osm.pbf')
        second_source = write_region(self.root / 'second.osm.pbf', offset=10)
        first, _ = self.region('first', first_source)
        second, _ = self.region('second', second_source)
        combined = self.root / 'combined'
        records = combined / 'stages'
        records.mkdir(parents=True)
        run(
            'merge',
            '--region',
            f'first={first / "climbs.db"}',
            '--region',
            f'second={second / "climbs.db"}',
            '--output',
            combined / 'merged.db',
            '--staging',
            combined / 'staging.db',
            '--record',
            records / 'merge.json',
        )
        run(
            'places',
            '--merged',
            combined / 'merged.db',
            '--output',
            combined / 'climbs.db',
            '--osm-file',
            first_source,
            '--osm-file',
            second_source,
            '--record',
            records / 'places.json',
        )
        self.tiles(combined)
        run(
            'report',
            '--directory',
            combined,
            *[
                item
                for name in ('merge', 'places', 'way_geojson', 'pmtiles')
                for item in ('--input-record', records / f'{name}.json')
            ],
            '--output',
            combined / 'report.json',
            '--build-kind',
            'combined',
            '--elevation-source',
            'copernicus',
            '--elevation-source',
            'viewfinder',
            '--record',
            records / 'report.json',
        )
        report = json.loads((combined / 'report.json').read_text())
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['tile_status'], 'completed')
        self.assertIs(type(report['hill_count']), int)
        self.assertEqual(report['hill_count'], 2)
        self.assertEqual(report['options']['elevation_source'], 'mixed')
        for name in ('climbs.db', 'gradients.pmtiles'):
            path = combined / name
            self.assertEqual(report['artifacts'][name], {'sha256': hash_file(path), 'bytes': path.stat().st_size})

    def test_download_records_timestamp_and_group_input_merges_sources(self):
        first = write_region(self.root / 'a.osm.pbf')
        second = write_region(self.root / 'b.osm.pbf', offset=10)
        output = self.root / 'group.osm.pbf'
        run(
            'group-input',
            '--source',
            first,
            '--source',
            second,
            '--output',
            output,
            '--snapshot',
            TIMESTAMP,
            '--min-free-disk-gib',
            0,
            '--record',
            self.root / 'g.json',
        )
        record = json.loads((self.root / 'g.json').read_text())
        self.assertEqual(record['selection_mode'], 'all_highways')
        self.assertEqual(record['selected_ways'], 2)
        self.assertIn('elapsed_seconds', record)

    def test_audit_parses_group_snapshots(self):
        first = write_region(self.root / 'a.osm.pbf')
        second = write_region(self.root / 'b.osm.pbf', offset=10, timestamp=None)
        run(
            'audit',
            '--group',
            f'first={first}={TIMESTAMP}',
            '--group',
            f'second={second}=-',
            '--database',
            self.root / 'audit.db',
            '--min-free-disk-gib',
            0,
            '--record',
            self.root / 'audit.json',
        )
        record = json.loads((self.root / 'audit.json').read_text())
        self.assertEqual(record['groups']['first']['osm_timestamp'], TIMESTAMP)
        self.assertIsNone(record['groups']['second']['osm_timestamp'])

    def test_graph_rejects_input_from_another_snapshot_before_building(self):
        source = write_region(self.root / 'a.osm.pbf')
        graph = self.root / 'graph.sqlite'
        with self.assertRaisesRegex(
            ValueError, f'OSM timestamp {TIMESTAMP} does not match snapshot 2026-10-13T20:21:12Z'
        ):
            stages.graph(source, graph, snapshot='2026-10-13T20:21:12Z', min_free_disk_gib=0)
        self.assertFalse(graph.exists())

    def test_download_from_another_snapshot_names_groups_and_is_not_kept(self):
        served = self.root / 'served'
        served.mkdir()
        body = write_region(served / 'area-261014.osm.pbf').read_bytes()
        server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=str(served)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        output = self.root / 'area.osm.pbf'
        with self.assertRaisesRegex(ValueError, 'solo, west: OSM timestamp .* does not match snapshot 2026-10-13'):
            stages.download(
                f'http://127.0.0.1:{server.server_port}/area-261014.osm.pbf',
                len(body),
                hashlib.md5(body).hexdigest(),
                output,
                snapshot='2026-10-13T20:21:12Z',
                groups=['solo', 'west'],
                min_free_disk_gib=0,
            )
        self.assertFalse(output.exists())


class EmptyTileValidationTest(unittest.TestCase):
    def test_empty_status_accepts_zero_byte_placeholder_and_rejects_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_pbf(root / 'empty.osm.pbf', {}, [])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                from vertfinder_pipeline import process

                with closing(process.open_climbs_db(root / 'climbs.db')):
                    pass
                process.build_way_tiles_geojson(root / 'climbs.db', root / 'gradients-ways.geojson')
            from vertfinder_pipeline.regional_artifacts import hash_artifacts

            report = {
                'status': 'completed',
                'tile_status': 'empty',
                'hill_count': 0,
                'tile_features': 0,
                'artifacts': hash_artifacts(root, ['climbs.db', 'gradients-ways.geojson']),
            }
            (root / 'gradients.pmtiles').write_bytes(b'')
            validate_attempt(root, report)
            (root / 'gradients.pmtiles').write_bytes(b'x')
            with self.assertRaises(ValueError):
                validate_attempt(root, report)
