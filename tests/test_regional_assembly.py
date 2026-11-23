import copy
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vertfinder_pipeline import process, regional_assembly, regional_build
from vertfinder_pipeline.models import Way
from vertfinder_pipeline.regional_artifacts import hash_artifacts


class AssemblyFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def database(self, name, specs, highway='path'):
        path = self.root / f'{name}.db'
        ways: list[Way] = []
        latitudes: list[float] = []
        longitudes: list[float] = []
        elevations: list[float] = []
        for identifier, latitude, longitude, title in specs:
            first = len(latitudes)
            latitudes.extend([latitude] * 3)
            longitudes.extend([longitude, longitude + 0.005, longitude + 0.01])
            elevations.extend([0, 50, 100])
            ways.append(
                {
                    'id': identifier,
                    'nodes': [first, first + 1, first + 2],
                    'name': title,
                    'highway': highway,
                    'pavement': False,
                }
            )
        with redirect_stdout(StringIO()):
            process.build_climbs_database(ways, latitudes, longitudes, elevations, path)
        return {'id': name, 'database': str(path)}

    def rows(self, path):
        with closing(sqlite3.connect(path)) as db:
            return {
                table: db.execute(f'SELECT * FROM {table} ORDER BY 1').fetchall()
                for table in ('climbs', 'way_geometry', 'climbs_rtree')
            }

    def merge(self, inputs, suffix='out'):
        path = self.root / f'{suffix}.db'
        result = regional_assembly.merge_databases(inputs, path, self.root / f'{suffix}-stage.db')
        return path, result


class MergeTest(AssemblyFixture):
    def test_disjoint_union_is_order_independent_and_inputs_unchanged(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        b = self.database('b', [(10, 52, 13, 'B')])
        before = [Path(item['database']).read_bytes() for item in (a, b)]
        first, result = self.merge([a, b])
        second, shuffled = self.merge([b, a], 'shuffled')
        self.assertEqual(result['hill_count'], 2)
        self.assertEqual(result['duplicate_copies'], 0)
        self.assertEqual(self.rows(first), self.rows(second))
        self.assertEqual(result, shuffled)
        self.assertEqual([row[0] for row in self.rows(first)['climbs']], ['10', '20'])
        with closing(sqlite3.connect(a['database'])) as db:
            (expected,) = db.execute('SELECT gap_dist_m FROM climbs').fetchone()
        with closing(sqlite3.connect(first)) as db:
            self.assertEqual(db.execute("SELECT gap_dist_m FROM climbs WHERE way_id='20'").fetchone(), (expected,))
        for path in (first, second):
            process.build_way_tiles_geojson(path, path.with_suffix('.json'))
        self.assertEqual(first.with_suffix('.json').read_bytes(), second.with_suffix('.json').read_bytes())
        self.assertEqual(before, [Path(item['database']).read_bytes() for item in (a, b)])

    def test_steps_flag_is_carried_into_merged_database(self):
        a = self.database('a', [(20, 51, -2, 'A')], highway='steps')
        b = self.database('b', [(10, 52, 13, 'B')])
        merged, _ = self.merge([a, b])
        with closing(sqlite3.connect(merged)) as db:
            self.assertEqual(
                db.execute('SELECT way_id, has_steps FROM climbs ORDER BY way_id').fetchall(), [('10', 0), ('20', 1)]
            )

    def test_exact_semantic_duplicates_are_retained_once_with_memberships(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        b = self.database('b', [(20, 51, -2, 'A')])
        with closing(sqlite3.connect(b['database'])) as db, db:
            text = db.execute('SELECT geometry FROM way_geometry').fetchone()[0]
            db.execute('UPDATE way_geometry SET geometry=?', (json.dumps(json.loads(text), indent=2),))
        _, result = self.merge([a, b])
        self.assertEqual(result['hill_count'], 1)
        self.assertEqual(result['duplicate_copies'], 1)
        self.assertEqual(result['duplicates'], [{'way_id': '20', 'regions': ['a', 'b']}])

    def test_same_id_metadata_or_geometry_conflict_is_rejected(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        for specs in [[(20, 51, -2, 'Renamed')], [(20, 51, -1, 'A')]]:
            b = self.database('b', specs)
            with self.assertRaisesRegex(ValueError, 'conflict'):
                self.merge([a, b], 'conflict')

    def test_shared_edge_with_different_ids_is_rejected(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        b = self.database('b', [(21, 51, -2, 'B')])
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.merge([a, b])

    def test_numerically_identical_edge_encodings_are_rejected(self):
        for latitude, alternate in [(51, 51.0), (0.0, -0.0)]:
            a = self.database('a', [(20, latitude, -2, 'A')])
            b = self.database('b', [(21, alternate, -2.0, 'B')])
            with self.subTest(latitude=latitude, alternate=alternate), self.assertRaisesRegex(ValueError, 'overlap'):
                self.merge([a, b], 'numeric')

    def test_reversed_shared_edge_is_rejected(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        b = self.database('b', [(21, 51, -2, 'B')])
        with closing(sqlite3.connect(b['database'])) as db, db:
            segments = json.loads(db.execute('SELECT geometry FROM way_geometry').fetchone()[0])
            segments = [
                {'coords': list(reversed(segment['coords'])), 'gradient': -segment['gradient']}
                for segment in reversed(segments)
            ]
            db.execute('UPDATE way_geometry SET geometry=?', (json.dumps(segments),))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.merge([a, b])

    def test_within_region_overlap_is_preserved_but_duplicate_membership_exposes_conflict(self):
        a = self.database('a', [(20, 51, -2, 'A'), (21, 51, -2, 'B')])
        _, result = self.merge([a])
        self.assertEqual(result['hill_count'], 2)
        b = self.database('b', [(20, 51, -2, 'A')])
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.merge([a, b], 'overlap')

    def test_empty_union_has_valid_serving_schema(self):
        a = self.database('a', [])
        path, result = self.merge([a])
        self.assertEqual(result['hill_count'], 0)
        self.assertEqual(self.rows(path)['climbs'], [])

    def test_aliases_are_rejected_without_mutating_input(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        source = Path(a['database'])
        before = source.read_bytes()
        alias = self.root / 'alias.db'
        alias.hardlink_to(source)
        with self.assertRaises(ValueError):
            regional_assembly.merge_databases([a], alias, self.root / 'stage.db')
        self.assertEqual(source.read_bytes(), before)


class AssemblyLifecycleTest(AssemblyFixture):
    def test_final_signature_rejection_retains_staging_database(self):
        self.report('a', [(20, 51, -2, 'A')])
        original = regional_assembly._fingerprint
        calls = 0

        def changed(*args):
            nonlocal calls
            calls += 1
            return original(*args) if calls == 1 else '0' * 64

        with patch('vertfinder_pipeline.regional_assembly._fingerprint', side_effect=changed):
            with self.assertRaisesRegex(RuntimeError, 'changed during processing'):
                self.run_assembly()
        attempt = next((self.root / 'combined-builds/combined/attempts').iterdir())
        self.assertTrue((attempt / 'staging.db').is_file())
        self.assertEqual(json.loads((attempt / 'report.json').read_text())['status'], 'failed')
        self.assertFalse((self.root / 'combined-builds/combined/completed.json').exists())

    def test_tiling_uses_one_thread_for_assembly(self):
        self.report('a', [(20, 51, -2, 'A')])
        self.manifest.write_text(json.dumps(self.data))
        config = regional_assembly.load_assembly_manifest(self.manifest)
        attempt = self.root / 'thread-worker'
        attempt.mkdir()
        run = subprocess.run

        def inspected(command, *args, **kwargs):
            if '-Z10' in command:
                self.assertEqual(kwargs['env']['TIPPECANOE_MAX_THREADS'], '1')
            return run(command, *args, **kwargs)

        with patch('subprocess.run', side_effect=inspected):
            report = regional_assembly.run_assembly_worker(config, attempt)
        self.assertEqual(report['tile_status'], 'completed')

    def setUp(self):
        super().setUp()
        self.versions = regional_build.tool_versions()
        self.manifest = self.root / 'assembly.json'
        self.data: dict[str, Any] = {
            'version': 1,
            'output_root': 'combined-builds',
            'min_free_disk_gib': 0,
            'regions': [],
        }

    def report(self, identifier, specs):
        source = self.database(identifier, specs)
        directory = self.root / identifier
        directory.mkdir()
        Path(source['database']).replace(directory / 'climbs.db')
        geojson = directory / 'gradients-ways.geojson'
        count = process.build_way_tiles_geojson(directory / 'climbs.db', geojson)
        if count:
            subprocess.run(
                [
                    'tippecanoe',
                    '-o',
                    str(directory / 'gradients.pmtiles'),
                    '-Z10',
                    '-z16',
                    '--layer=gradients',
                    str(geojson),
                ],
                check=True,
                capture_output=True,
                env={**os.environ, 'TIPPECANOE_MAX_THREADS': '2'},
            )
        report = {
            'status': 'completed',
            'build_kind': 'regional',
            'region': {'id': identifier},
            'pipeline_signature': regional_build.pipeline_signature(self.versions),
            'fingerprint': 'f' * 64,
            'options': regional_build.BUILD_OPTIONS,
            'versions': self.versions,
            'snapshot_status': 'unverified',
            'coverage_status': 'not_declared',
            'hill_count': len(specs),
            'tile_features': count,
            'tile_status': 'completed' if count else 'empty',
            'artifacts': hash_artifacts(
                directory, ['climbs.db', 'gradients-ways.geojson'] + (['gradients.pmtiles'] if count else [])
            ),
        }
        path = directory / 'report.json'
        regional_build.atomic_json(path, report)
        self.data['regions'].append({'id': identifier, 'report': str(path)})
        return path

    def run_assembly(self):
        self.manifest.write_text(json.dumps(self.data))
        return regional_assembly.run_assembly(self.manifest)

    def pointer(self):
        return json.loads((self.root / 'combined-builds/combined/completed.json').read_text())

    def test_compatible_inputs_build_reuse_and_recover_corrupt_output(self):
        self.report('a', [(20, 51, -2, 'A')])
        self.report('b', [(10, 52, 13, 'B')])
        built = self.run_assembly()
        self.assertEqual(built['status'], 'built')
        before = self.pointer()
        self.data['regions'].reverse()
        self.assertEqual(self.run_assembly()['status'], 'reused')
        self.assertEqual(before, self.pointer())
        (Path(built['attempt']) / 'gradients.pmtiles').write_bytes(b'corrupt')
        self.assertEqual(self.run_assembly()['status'], 'built')
        self.assertNotEqual(before, self.pointer())

    def test_changed_report_invalidates_completed_attempt(self):
        source = self.report('a', [(20, 51, -2, 'A')])
        self.run_assembly()
        before = self.pointer()
        report = json.loads(source.read_text())
        report['snapshot_status'] = 'changed-unverified-label'
        source.write_text(json.dumps(report))
        self.assertEqual(self.run_assembly()['status'], 'built')
        self.assertNotEqual(before, self.pointer())

    def test_new_module_change_rejects_incompatible_regional_report(self):
        self.report('a', [(20, 51, -2, 'A')])
        actual = regional_build.hash_file

        def changed(path):
            return '0' * 64 if Path(path).name == 'climb_cores.py' else actual(path)

        with patch.object(regional_build, 'hash_file', changed):
            with self.assertRaisesRegex(ValueError, 'Incompatible regional report'):
                self.run_assembly()

    def test_incompatible_or_corrupt_sources_during_reuse_are_rejected(self):
        source = self.report('a', [(20, 51, -2, 'A')])
        self.run_assembly()
        original_report = source.read_bytes()
        database = source.parent / 'climbs.db'
        original_database = database.read_bytes()
        original_reusable = regional_build._reusable
        for mutation in ('report', 'database'):

            def mutate_after_validation(*args, mutation=mutation):
                reused = original_reusable(*args)
                if mutation == 'report':
                    report = json.loads(source.read_text())
                    report['pipeline_signature'] = '0' * 64
                    source.write_text(json.dumps(report))
                else:
                    database.write_bytes(b'corrupt source artifact')
                return reused

            with (
                self.subTest(mutation=mutation),
                patch('vertfinder_pipeline.regional_build._reusable', side_effect=mutate_after_validation),
            ):
                with self.assertRaises(ValueError):
                    self.run_assembly()
            source.write_bytes(original_report)
            database.write_bytes(original_database)

    def test_numeric_overlap_does_not_publish_completion(self):
        self.report('a', [(20, 51, -2, 'A')])
        self.report('b', [(21, 51.0, -2.0, 'B')])
        with self.assertRaises(RuntimeError):
            self.run_assembly()
        self.assertFalse((self.root / 'combined-builds/combined/completed.json').exists())

    def test_failed_or_incompatible_source_reports_never_publish(self):
        source = self.report('a', [(20, 51, -2, 'A')])
        original = json.loads(source.read_text())
        mutations: list[dict[str, Any]] = [
            {'status': 'failed'},
            {'pipeline_signature': '0' * 64},
            {'build_kind': 'experiment'},
            {'options': {**original['options'], 'min_dist_m': 100}},
        ]
        for changes in mutations:
            source.write_text(json.dumps({**original, **changes}))
            with self.assertRaises(ValueError):
                self.run_assembly()
            self.assertFalse((self.root / 'combined-builds/combined/completed.json').exists())

    def test_manifest_types_unknown_keys_and_output_aliases_rejected(self):
        self.report('a', [])
        original = copy.deepcopy(self.data)
        mutations: list[dict[str, Any]] = [
            {'version': True},
            {'unknown': 1},
            {'min_free_disk_gib': True},
            {'output_root': '.'},
            {'output_root': str(self.root / 'a')},
            {'output_root': str(regional_build.PACKAGE)},
        ]
        for changes in mutations:
            self.data = {**original, **changes}
            with self.assertRaises(ValueError):
                self.run_assembly()
        self.data = copy.deepcopy(original)
        self.data['regions'][0]['id'] = '../escape'
        with self.assertRaises(ValueError):
            self.run_assembly()

    def test_empty_assembly_has_no_archive(self):
        self.report('a', [])
        built = self.run_assembly()
        report = json.loads((Path(built['attempt']) / 'report.json').read_text())
        self.assertEqual(report['hill_count'], 0)
        self.assertEqual(report['tile_status'], 'empty')
        self.assertFalse((Path(built['attempt']) / 'gradients.pmtiles').exists())
        self.assertEqual(self.run_assembly()['status'], 'reused')

    def test_nonobject_worker_diagnostics_preserve_supervisor_fields(self):
        self.report('a', [])

        def stopped(command, attempt, lock_fd, **options):
            (attempt / 'report.json').write_text('null')
            options['observations'].update(
                exit_code=-9,
                peak_rss_bytes=12345,
                sampled_peak_rss_bytes=12345,
                min_free_disk_bytes=1,
                stop_reason='disk_reserve',
            )
            return -9, 12345

        with patch('vertfinder_pipeline.regional_build._run_child', side_effect=stopped):
            with self.assertRaises(RuntimeError):
                self.run_assembly()
        report = json.loads(next((self.root / 'combined-builds/combined/attempts').glob('*/report.json')).read_text())
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['stop_reason'], 'disk_reserve')
        self.assertEqual(report['exit_code'], -9)
        self.assertEqual(report['peak_rss_bytes'], 12345)

    def test_failed_tile_command_preserves_previous_completed_pointer(self):
        self.report('a', [(20, 51, -2, 'A')])
        self.run_assembly()
        before = self.pointer()
        binary = self.root / 'bin'
        binary.mkdir()
        tool = binary / 'tippecanoe'
        tool.write_text(
            f'#!{sys.executable}\nimport sys\n'
            'if "--version" in sys.argv:\n print("fixture tool")\n sys.exit(0)\n'
            'sys.exit(7)\n'
        )
        tool.chmod(0o755)
        with patch.dict(os.environ, {'PATH': f'{binary}{os.pathsep}{os.environ["PATH"]}'}):
            with self.assertRaises(RuntimeError):
                self.run_assembly()
        self.assertEqual(before, self.pointer())

    def test_concurrent_assembly_lock_is_rejected(self):
        self.report('a', [])
        root = self.root / 'combined-builds'
        root.mkdir()
        with (root / '.runner.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(RuntimeError):
                self.run_assembly()

    def test_sigterm_assembly_preserves_failed_attempt_and_releases_lock(self):
        self.report('a', [(20, 51, -2, 'A')])
        self.manifest.write_text(json.dumps(self.data))
        directory = self.root / 'bin'
        directory.mkdir()
        marker = self.root / 'tile-started'
        tool = directory / 'tippecanoe'
        tool.write_text(
            f'#!{sys.executable}\nimport sys,time\n'
            'if "--version" in sys.argv:\n print("fixture tool")\n sys.exit(0)\n'
            f'open({str(marker)!r},"w").write("started")\ntime.sleep(60)\n'
        )
        tool.chmod(0o755)
        env = {**os.environ, 'PATH': f'{directory}{os.pathsep}{os.environ["PATH"]}'}
        command = [*regional_build.cli_command('assemble-regions'), '--manifest', str(self.manifest)]
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=10)
            self.assertNotEqual(child.returncode, 0)
            self.assertFalse((self.root / 'combined-builds/combined/completed.json').exists())
            path = next((self.root / 'combined-builds/combined/attempts').glob('*/report.json'))
            self.assertEqual(json.loads(path.read_text())['status'], 'failed')
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate()
        self.assertEqual(self.run_assembly()['status'], 'built')
