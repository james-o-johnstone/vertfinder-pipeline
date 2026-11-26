import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import osmium
import yaml

from tests.test_elevation_sources import write_tile
from tests.test_osm_extract import TIMESTAMP
from vertfinder_pipeline.files import hash_file

ROOT = Path(__file__).resolve().parents[1]
SNAKEFILE = ROOT / 'workflow' / 'Snakefile'


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def write_source(path, nodes, ways, places=()):
    header = osmium.io.Header()
    header.set('osmosis_replication_timestamp', TIMESTAMP)
    with osmium.SimpleWriter(str(path), header=header) as writer:
        for identifier, (lat, lon) in sorted(nodes.items()):
            writer.add_node(osmium.osm.mutable.Node(id=identifier, version=1, location=(lon, lat)))
        for identifier, (lat, lon), name in places:
            writer.add_node(
                osmium.osm.mutable.Node(
                    id=identifier, version=1, location=(lon, lat), tags={'place': 'village', 'name': name}
                )
            )
        for identifier, references in ways:
            writer.add_way(osmium.osm.mutable.Way(id=identifier, version=1, nodes=references, tags={'highway': 'path'}))


def planned_jobs(output):
    jobs = []
    for block in re.split(r'\n\s*\n', output):
        rule = re.search(r'^rule (\w+):', block, re.MULTILINE)
        if rule:
            wildcards = re.search(r'^\s+wildcards: (.+)$', block, re.MULTILINE)
            values = dict(item.split('=', 1) for item in wildcards.group(1).split(', ')) if wildcards else {}
            jobs.append((rule.group(1), values.get('group') or values.get('prefix', '').removeprefix('regions/')))
    return jobs


class WorkflowTest(unittest.TestCase):
    served: tempfile.TemporaryDirectory[str]
    template: tempfile.TemporaryDirectory[str]
    solo: dict[str, Any]
    built: Path
    first_run: subprocess.CompletedProcess[str]

    @classmethod
    def setUpClass(cls):
        cls.served = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.served.cleanup)
        served = Path(cls.served.name)
        write_source(
            served / 'solo-261014.osm.pbf',
            {11: (50.5, -2.7), 12: (50.5, -2.696), 13: (50.5, -2.692)},
            [(111, [11, 12, 13])],
        )
        body = (served / 'solo-261014.osm.pbf').read_bytes()
        server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=str(served)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.solo = {
            'url': f'http://127.0.0.1:{server.server_port}/solo-261014.osm.pbf',
            'bytes': len(body),
            'md5': hashlib.md5(body).hexdigest(),
        }
        cls.template = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.template.cleanup)
        cls.built = Path(cls.template.name) / 'built'
        cls.prepare(cls.built)
        cls.first_run = cls.snakemake(cls.built)

    @classmethod
    def prepare(cls, root):
        data = root / 'data'
        data.mkdir(parents=True)
        write_source(
            data / 'a.osm.pbf',
            {1: (51.5, -2.7), 2: (51.5, -2.696), 3: (51.5, -2.692)},
            [(101, [1, 2, 3])],
            places=[(900, (51.501, -2.69), 'Westbury')],
        )
        write_source(data / 'b.osm.pbf', {3: (51.5, -2.692), 4: (51.5, -2.688)}, [(102, [3, 4])])
        cache = root / 'resources' / 'elevation' / 'copernicus'
        cache.mkdir(parents=True)
        write_tile(cache, values=((0, 30000), (0, 30000)))
        write_tile(cache, lat=50, values=((0, 30000), (0, 30000)))
        cls.write_config(
            root,
            {
                'elevation_source': 'copernicus',
                'min_free_disk_gib': 0,
                'max_rss_gib': 2,
                'sources': {
                    'a': {'path': 'data/a.osm.pbf'},
                    'b': {'path': 'data/b.osm.pbf'},
                    'solo': dict(cls.solo),
                },
                'groups': {
                    'pair': {'sources': ['a', 'b']},
                    'solo': {'sources': ['solo'], 'snapshot': TIMESTAMP, 'elevation_source': 'copernicus'},
                },
            },
        )

    @staticmethod
    def write_config(root, config):
        (root / 'config.yaml').write_text(yaml.safe_dump(config))

    @staticmethod
    def read_config(root):
        return yaml.safe_load((root / 'config.yaml').read_text())

    @staticmethod
    def snakemake(root, *extra):
        return subprocess.run(
            [
                sys.executable,
                '-m',
                'snakemake',
                '--snakefile',
                str(SNAKEFILE),
                '--directory',
                str(root),
                '--configfile',
                str(root / 'config.yaml'),
                '--cores',
                '2',
                *extra,
            ],
            capture_output=True,
            text=True,
            timeout=600,
            env={**os.environ, 'PATH': f'{Path(sys.executable).parent}{os.pathsep}{os.environ["PATH"]}'},
        )

    def setUp(self):
        self.assertEqual(self.first_run.returncode, 0, self.first_run.stderr[-5000:])
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'copy'
        shutil.copytree(self.built, self.root, symlinks=True)

    def dry_run(self):
        result = self.snakemake(self.root, '--dry-run')
        self.assertEqual(result.returncode, 0, result.stderr[-5000:])
        return result.stdout

    def test_full_build_produces_deployable_dataset(self):
        combined = self.root / 'results' / 'combined'
        report = json.loads((combined / 'report.json').read_text())
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['tile_status'], 'completed')
        self.assertEqual(report['hill_count'], 2)
        for name in ('climbs.db', 'gradients.pmtiles'):
            path = combined / name
            self.assertEqual(report['artifacts'][name], {'sha256': hash_file(path), 'bytes': path.stat().st_size})
        with closing(sqlite3.connect(combined / 'climbs.db')) as db:
            self.assertGreaterEqual(db.execute('SELECT count(*) FROM climb_places').fetchone()[0], 1)
        for pattern in ('graph.sqlite', 'heights.sqlite', 'merged.db', 'staging.db', 'ownership.db'):
            self.assertEqual(list((self.root / 'results').rglob(pattern)), [], pattern)
        solo = json.loads((self.root / 'results' / 'regions' / 'solo' / 'report.json').read_text())
        self.assertEqual(solo['inputs']['osm']['osm_timestamp'], TIMESTAMP)

    def test_second_run_does_nothing(self):
        self.assertIn('Nothing to be done', self.dry_run())

    def test_changing_stage_limits_does_not_rerun_anything(self):
        config = self.read_config(self.root)
        config['max_rss_gib'] = 3
        config['stage_max_rss_gib'] = {'places': 4}
        config['min_free_disk_gib'] = 0.5
        self.write_config(self.root, config)
        self.assertIn('Nothing to be done', self.dry_run())

    def test_adding_a_group_does_not_rebuild_existing_groups(self):
        write_source(
            self.root / 'data' / 'c.osm.pbf',
            {21: (51.6, -2.7), 22: (51.6, -2.696), 23: (51.6, -2.692)},
            [(121, [21, 22, 23])],
        )
        config = self.read_config(self.root)
        config['sources']['c'] = {'path': 'data/c.osm.pbf'}
        config['groups']['third'] = {'sources': ['c']}
        self.write_config(self.root, config)
        jobs = planned_jobs(self.dry_run())
        self.assertIn(('audit', ''), jobs)
        self.assertIn(('graph', 'third'), jobs)
        self.assertNotIn(('graph', 'pair'), jobs)
        self.assertNotIn(('graph', 'solo'), jobs)
        self.assertIn(('merge', ''), jobs)
        regions = self.root / 'results' / 'regions'
        before = {group: (regions / group / 'climbs.db').stat().st_mtime_ns for group in ('pair', 'solo')}
        result = self.snakemake(self.root)
        self.assertEqual(result.returncode, 0, result.stderr[-5000:])
        self.assertEqual({group: (regions / group / 'climbs.db').stat().st_mtime_ns for group in before}, before)
        report = json.loads((self.root / 'results' / 'combined' / 'report.json').read_text())
        self.assertEqual(report['hill_count'], 3)
        self.assertIn('Nothing to be done', self.dry_run())

    def test_changing_group_elevation_source_reruns_only_that_group(self):
        config = self.read_config(self.root)
        config['groups']['solo']['elevation_source'] = 'viewfinder'
        self.write_config(self.root, config)
        jobs = planned_jobs(self.dry_run())
        self.assertIn(('elevations', 'solo'), jobs)
        self.assertEqual([job for job in jobs if job[1] == 'pair'], [])
        self.assertNotIn(('audit', ''), jobs)
        for rule in ('merge', 'places', 'combined_report'):
            self.assertIn((rule, ''), jobs)

    def test_failed_elevations_keep_graph(self):
        shutil.rmtree(self.root / 'results')
        shutil.rmtree(self.root / '.snakemake')
        tile = next((self.root / 'resources' / 'elevation' / 'copernicus').glob('*N50_00_W003*'))
        original = tile.read_bytes()
        tile.write_bytes(b'not a tiff')
        result = self.snakemake(self.root)
        self.assertNotEqual(result.returncode, 0)
        region = self.root / 'results' / 'regions' / 'solo'
        self.assertTrue((region / 'graph.sqlite').is_file())
        self.assertFalse((region / 'heights.sqlite').exists())
        tile.write_bytes(original)
        jobs = planned_jobs(self.dry_run())
        self.assertIn(('elevations', 'solo'), jobs)
        self.assertNotIn(('graph', 'solo'), jobs)

    def test_shared_road_between_groups_stops_before_graph(self):
        shutil.rmtree(self.root / 'results')
        shutil.rmtree(self.root / '.snakemake')
        config = self.read_config(self.root)
        config['groups'] = {'first': {'sources': ['a']}, 'second': {'sources': ['b']}}
        self.write_config(self.root, config)
        result = self.snakemake(self.root, '--cores', '1')
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stdout + result.stderr, r'Shared eligible node 3: first, second')
        self.assertEqual(list((self.root / 'results').rglob('graph.sqlite')), [])

    def test_downloaded_source_from_another_date_fails_before_its_graph(self):
        shutil.rmtree(self.root / 'results')
        shutil.rmtree(self.root / '.snakemake')
        (self.root / 'resources' / 'osm' / 'solo.osm.pbf').unlink()
        config = self.read_config(self.root)
        config['groups']['solo']['snapshot'] = '2026-10-13T20:21:12Z'
        self.write_config(self.root, config)
        result = self.snakemake(self.root)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(
            result.stdout + result.stderr,
            f'solo: OSM timestamp {TIMESTAMP} does not match snapshot 2026-10-13T20:21:12Z',
        )
        self.assertFalse((self.root / 'results' / 'regions' / 'solo' / 'graph.sqlite').exists())
        self.assertFalse((self.root / 'resources' / 'osm' / 'solo.osm.pbf').exists())
