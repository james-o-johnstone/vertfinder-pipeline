import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np

from tests.osm_fixtures import write_osm
from tests.test_elevation_sources import write_tile
from vertfinder_pipeline import regional_build


class ManifestFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.osm = self.root / 'input.osm'
        self.osm.write_text('<osm version="0.6"></osm>')
        self.manifest = self.root / 'manifest.json'
        self.data: dict[str, Any] = {
            'version': 1,
            'output_root': 'builds',
            'elevation_cache': 'cache',
            'elevation_source': 'copernicus',
            'regions': [
                {'id': 'test', 'osm_file': 'input.osm', 'provider': 'fixture', 'extract': 'test', 'snapshot': 'local'}
            ],
        }

    def load(self, data=None):
        self.manifest.write_text(json.dumps(data if data is not None else self.data))
        return regional_build.load_manifest(self.manifest)


class ManifestTest(ManifestFixture):
    def test_viewfinder_is_default_and_explicit_copernicus_remains_supported(self):
        data = copy.deepcopy(self.data)
        data.pop('elevation_source')
        self.assertEqual(self.load(data)['elevation_source'], 'viewfinder')
        self.assertEqual(self.load()['elevation_source'], 'copernicus')

    def test_resume_checkpoint_path_is_normalized_and_fingerprinted(self):
        checkpoint = self.root / 'checkpoint.json'
        checkpoint.write_text('{"version":1}')
        self.data['regions'][0]['resume_from'] = 'checkpoint.json'
        config = self.load()
        region = config['regions'][0]
        self.assertEqual(region['resume_from'], str(checkpoint))
        before = regional_build.fingerprint_region(config, region, {})
        checkpoint.write_text('{"version":2}')
        self.assertNotEqual(regional_build.fingerprint_region(config, region, {}), before)

    def test_sampled_memory_budget_is_normalized_and_validated(self):
        self.assertEqual(self.load().get('max_rss_gib'), 6)
        self.assertEqual(self.load({**self.data, 'max_rss_gib': 2})['max_rss_gib'], 2)
        for value in (0, -1, True, float('nan')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.load({**self.data, 'max_rss_gib': value})

    def test_relative_paths_resolve_against_manifest_without_creating_outputs(self):
        config = self.load()
        self.assertEqual(config['output_root'], str(self.root / 'builds'))
        self.assertEqual(config['regions'][0]['osm_file'], str(self.osm))
        self.assertEqual(config['min_free_disk_gib'], 30)
        self.assertFalse((self.root / 'builds').exists())

    def test_unknown_fields_types_and_ids_are_rejected(self):
        mutations: list[tuple[dict[str, Any], dict[str, Any]]] = [
            ({'version': True}, {}),
            ({'version': 2}, {}),
            ({'typo': 1}, {}),
            ({'regions': []}, {}),
            ({'min_free_disk_gib': True}, {}),
            ({'min_free_disk_gib': float('nan')}, {}),
            ({'min_free_disk_gib': -1}, {}),
            ({'elevation_source': 'skadi'}, {}),
            ({}, {'id': '../escape'}),
            ({}, {'snapshot': ''}),
            ({}, {'osm_file': 'missing.osm'}),
            ({}, {'unexpected': 1}),
            ({'output_root': 12}, {}),
        ]
        for root_changes, region_changes in mutations:
            data = copy.deepcopy(self.data)
            data['regions'][0].update(region_changes)
            data.update(root_changes)
            with self.subTest(root=root_changes, region=region_changes), self.assertRaises(ValueError):
                self.load(data)
        self.assertFalse((self.root / 'builds').exists())

    def test_duplicate_region_ids_are_rejected(self):
        self.data['regions'].append(copy.deepcopy(self.data['regions'][0]))
        with self.assertRaises(ValueError):
            self.load()

    def test_coverage_formats_and_invalid_coordinates(self):
        polygon = {'type': 'Polygon', 'coordinates': [[[-3, 51], [-2, 51], [-2, 52], [-3, 51]]]}
        coverage = self.root / 'coverage.json'
        self.data['regions'][0]['coverage'] = 'coverage.json'
        for geometry in [
            polygon,
            {'type': 'MultiPolygon', 'coordinates': [polygon['coordinates']]},
            {'type': 'Feature', 'geometry': polygon, 'properties': {}},
            {'type': 'FeatureCollection', 'features': [{'type': 'Feature', 'geometry': polygon}]},
        ]:
            coverage.write_text(json.dumps(geometry))
            self.assertEqual(self.load()['regions'][0]['coverage'], str(coverage))
        for geometry in [
            {'type': 'Point', 'coordinates': [-3, 51]},
            {'type': 'Polygon', 'coordinates': [[[181, 51], [-2, 51], [-2, 52], [181, 51]]]},
            {'type': 'Polygon', 'coordinates': [[[-3, 51], [-2, 51], [-2, 52], [-3, 52]]]},
            {'type': 'FeatureCollection', 'features': []},
        ]:
            coverage.write_text(json.dumps(geometry))
            with self.subTest(geometry=geometry), self.assertRaises(ValueError):
                self.load()

    def test_input_cache_and_output_aliases_are_rejected(self):
        for changes in [
            {'output_root': '.'},
            {'output_root': 'cache/builds'},
            {'elevation_cache': 'builds/cache'},
            {'output_root': str(regional_build.ROOT)},
            {'output_root': str(regional_build.PACKAGE)},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.load({**self.data, **changes})
        (self.root / 'alias').symlink_to(self.root / 'cache', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.load({**self.data, 'output_root': 'alias'})
        self.assertEqual(self.osm.read_text(), '<osm version="0.6"></osm>')


class FingerprintTest(ManifestFixture):
    def test_compatibility_signature_includes_adopted_implementation_modules(self):
        actual = regional_build.hash_file
        original = regional_build.pipeline_signature({})
        for filename in ('climb_cores.py', 'viewfinder.py', 'dataset_metadata.py'):

            def changed(path, filename=filename):
                return '0' * 64 if Path(path).name == filename else actual(path)

            with self.subTest(filename=filename), patch.object(regional_build, 'hash_file', changed):
                self.assertNotEqual(regional_build.pipeline_signature({}), original)

    def test_backend_source_change_invalidates_reuse(self):
        before = regional_build.pipeline_signature({})
        original = regional_build.hash_file

        def changed(path):
            return '0' * 64 if Path(path).name == 'disk_chaining.py' else original(path)

        with patch('vertfinder_pipeline.regional_build.hash_file', side_effect=changed):
            self.assertNotEqual(regional_build.pipeline_signature({}), before)

    def test_changed_input_and_tool_versions_invalidate_reuse_key(self):
        config = self.load()
        region = config['regions'][0]
        versions = {'python': '3.13', 'tippecanoe': '2.79', 'numpy': '2'}
        before = regional_build.fingerprint_region(config, region, versions)
        self.assertEqual(before, regional_build.fingerprint_region(config, region, versions))
        self.osm.write_text('<osm version="0.6" generator="different"></osm>')
        self.assertNotEqual(before, regional_build.fingerprint_region(config, region, versions))
        changed = regional_build.fingerprint_region(config, region, versions)
        self.assertNotEqual(changed, regional_build.fingerprint_region(config, region, {**versions, 'numpy': '3'}))
        self.assertNotEqual(changed, regional_build.fingerprint_region(config, {**region, 'snapshot': 'new'}, versions))

    def test_changed_implementation_and_coverage_invalidate_reuse_key(self):
        code = self.root / 'algorithm.py'
        code.write_text('original')
        coverage = self.root / 'coverage.json'
        coverage.write_text('{"type":"Polygon","coordinates":[[[-3,51],[-2,51],[-2,52],[-3,51]]]}')
        self.data['regions'][0]['coverage'] = 'coverage.json'
        config = self.load()
        region = config['regions'][0]
        with patch.object(regional_build, 'SOURCE_FILES', [code]):
            before = regional_build.fingerprint_region(config, region, {})
            code.write_text('changed')
            changed = regional_build.fingerprint_region(config, region, {})
            self.assertNotEqual(before, changed)
            coverage.write_text(coverage.read_text().replace('-3', '-4'))
            self.assertNotEqual(changed, regional_build.fingerprint_region(config, region, {}))

    def test_atomic_json_replaces_a_complete_document(self):
        path = self.root / 'state.json'
        regional_build.atomic_json(path, {'status': 'running'})
        regional_build.atomic_json(path, {'status': 'completed'})
        self.assertEqual(json.loads(path.read_text()), {'status': 'completed'})
        self.assertEqual(list(self.root.glob('*.partial')), [])


class RunnerRestartTest(ManifestFixture):
    def test_changed_sampled_terrain_rebuilds_but_unrelated_tile_does_not(self):
        self.run_build()
        original = self.pointer()
        write_tile(self.cache, lat=50)
        self.assertEqual(self.run_build()['regions'][0]['status'], 'reused')
        self.assertEqual(self.pointer(), original)
        write_tile(self.cache, values=((0, 35000), (0, 35000)))
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertNotEqual(self.pointer(), original)

    def test_corrupt_terrain_provenance_does_not_reuse_completion(self):
        self.run_build()
        original = self.pointer()
        path = self.attempt() / 'report.json'
        report = json.loads(path.read_text())
        report['elevation_inputs'] = ['invalid']
        path.write_text(json.dumps(report))
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertNotEqual(self.pointer(), original)

    def test_final_signature_rejection_retains_successful_worker_spool(self):
        original = regional_build.fingerprint_region
        calls = 0

        def changed(*args):
            nonlocal calls
            calls += 1
            return original(*args) if calls == 1 else '0' * 64

        with patch('vertfinder_pipeline.regional_build.fingerprint_region', side_effect=changed):
            with self.assertRaisesRegex(RuntimeError, 'changed during build'):
                self.run_build()
        attempt = next((self.root / 'builds/test/attempts').iterdir())
        self.assertTrue((attempt / 'graph.sqlite').is_file())
        self.assertEqual(json.loads((attempt / 'report.json').read_text())['status'], 'failed')
        self.assertFalse((self.root / 'builds/test/completed.json').exists())

    def test_cleanup_failure_preserves_accepted_build(self):
        with patch('vertfinder_pipeline.regional_build._cleanup_scratch', side_effect=OSError('scratch busy')):
            result = self.run_build()
        self.assertEqual(result['regions'][0]['status'], 'built')
        report = json.loads((self.attempt() / 'report.json').read_text())
        self.assertEqual(report['status'], 'completed')
        self.assertFalse(report['scratch_cleaned'])
        self.assertIn('scratch busy', report['scratch_cleanup_error'])
        self.assertTrue((self.attempt() / 'graph.sqlite').exists())

    def test_worker_uses_disk_backend_without_reference_extraction(self):
        config = self.load()
        attempt = self.root / 'disk-worker'
        attempt.mkdir()
        with (
            patch('vertfinder_pipeline.process.extract_ways', side_effect=AssertionError('legacy extraction used')),
            redirect_stdout(StringIO()),
        ):
            report = regional_build.run_worker(config, config['regions'][0], attempt)
        self.assertEqual(report['hill_count'], 1)
        self.assertEqual(report['options']['graph_backend'], 'sqlite')

    def test_validated_success_removes_only_owned_scratch(self):
        original = self.osm.read_bytes()
        self.run_build()
        attempt = self.attempt()
        self.assertFalse((attempt / 'graph.sqlite').exists())
        self.assertFalse((attempt / 'tile-tmp').exists())
        self.assertTrue((attempt / 'climbs.db').is_file())
        self.assertTrue((attempt / 'gradients.pmtiles').is_file())
        self.assertEqual(self.osm.read_bytes(), original)

    def test_failed_worker_retains_spool_and_never_marks_completed(self):
        config = self.load()
        attempt = self.root / 'failed-disk-worker'
        attempt.mkdir()
        with (
            patch('vertfinder_pipeline.disk_chaining.build_chains', side_effect=RuntimeError('injected graph failure')),
            redirect_stdout(StringIO()),
            self.assertRaisesRegex(RuntimeError, 'injected graph failure'),
        ):
            regional_build.run_worker(config, config['regions'][0], attempt)
        self.assertTrue((attempt / 'graph.sqlite').exists())
        self.assertEqual(json.loads((attempt / 'report.json').read_text())['status'], 'failed')
        self.assertFalse((attempt / 'completed.json').exists())

    def test_tiling_uses_one_thread_for_region(self):
        config = self.load()
        attempt = self.root / 'tile-worker'
        attempt.mkdir()
        run = subprocess.run

        def inspected(command, *args, **kwargs):
            if '-Z10' in command:
                self.assertEqual(kwargs['env']['TIPPECANOE_MAX_THREADS'], '1')
            return run(command, *args, **kwargs)

        with patch('subprocess.run', side_effect=inspected), redirect_stdout(StringIO()):
            report = regional_build.run_worker(config, config['regions'][0], attempt)
        self.assertEqual(report['tile_status'], 'completed')

    def test_nonobject_worker_report_does_not_lose_supervisor_observations(self):
        def stopped(command, attempt, lock_fd, **options):
            (attempt / 'report.json').write_text('[]')
            options['observations'].update(
                exit_code=-9,
                peak_rss_bytes=12345,
                sampled_peak_rss_bytes=12345,
                min_free_disk_bytes=1,
                stop_reason='disk_reserve',
            )
            return -9, 12345

        self.load()
        with patch('vertfinder_pipeline.regional_build._run_child', side_effect=stopped):
            with self.assertRaises(RuntimeError):
                self.run_build()
        report = regional_build.read_json(next((self.root / 'builds/test/attempts').glob('*/report.json')))
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['stop_reason'], 'disk_reserve')
        self.assertEqual(report['exit_code'], -9)
        self.assertEqual(report['peak_rss_bytes'], 12345)

    def setUp(self):
        super().setUp()
        self.data['min_free_disk_gib'] = 0
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        write_tile(self.cache, values=((0, 30000), (0, 30000)))
        self.write_input(self.osm)

    def write_input(self, path, empty=False):
        write_osm(
            path,
            {1: (51.5, -2.7), 2: (51.5, -2.696), 3: (51.5, -2.692)},
            [] if empty else [{'id': 101, 'nodes': [1, 2, 3], 'tags': {'highway': 'path'}}],
        )

    def run_build(self):
        self.load()
        return regional_build.run_manifest(self.manifest)

    def pointer(self, identifier='test'):
        return json.loads((self.root / 'builds' / identifier / 'completed.json').read_text())

    def attempt(self, identifier='test'):
        return self.root / 'builds' / identifier / self.pointer(identifier)['attempt']

    def test_restart_reuses_verified_outputs_and_rebuilds_corrupt_or_changed_input(self):
        first = self.run_build()
        pointer = self.pointer()
        attempt = self.attempt()
        self.assertEqual(first['regions'][0]['status'], 'built')
        report = json.loads((attempt / 'report.json').read_text())
        self.assertEqual(report['hill_count'], 1)
        self.assertNotEqual(report['worker_pid'], os.getpid())
        self.assertGreater(report['peak_rss_bytes'], 0)
        self.assertEqual(len(report['pipeline_signature']), 64)
        self.assertEqual(report['build_kind'], 'regional')
        self.assertEqual(report['inputs']['osm']['bytes'], self.osm.stat().st_size)
        self.assertEqual(len(report['inputs']['osm']['sha256']), 64)
        self.assertFalse((attempt / 'gradients.geojson').exists())
        self.assertEqual(self.run_build()['regions'][0]['status'], 'reused')
        self.assertEqual(pointer, self.pointer())
        (attempt / 'gradients.pmtiles').write_bytes(b'corrupt')
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertNotEqual(pointer, self.pointer())
        previous = self.pointer()
        self.osm.write_text(self.osm.read_text().replace('id="101"', 'id="102"'))
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertNotEqual(previous, self.pointer())
        self.assertTrue(attempt.is_dir())

    def test_viewfinder_worker_records_actual_source_and_dataset_credit(self):
        from vertfinder_pipeline.dataset_metadata import read_metadata

        self.data['elevation_source'] = 'viewfinder'
        values = np.tile(np.arange(3601, dtype='>i2') * 4, (3601, 1)).astype('>i2')
        (self.cache / 'N51W003.hgt').write_bytes(values.tobytes())
        config = self.load()
        attempt = self.root / 'viewfinder-worker'
        attempt.mkdir()
        with redirect_stdout(StringIO()):
            report = regional_build.run_worker(config, config['regions'][0], attempt)
        self.assertEqual(report['options']['elevation_source'], 'viewfinder')
        self.assertEqual(report['hill_count'], 1)
        self.assertEqual(read_metadata(attempt / 'climbs.db')['elevationSources'], ['viewfinder'])

    def test_batch_stops_on_failure_then_reuses_successful_regions_in_order(self):
        for identifier in ('second', 'third'):
            path = self.root / f'{identifier}.osm'
            self.write_input(path)
            self.data['regions'].append({**self.data['regions'][0], 'id': identifier, 'osm_file': str(path)})
        (self.root / 'third.osm').write_text('malformed OSM')
        with self.assertRaises(RuntimeError):
            self.run_build()
        first, second = self.pointer(), self.pointer('second')
        self.assertFalse((self.root / 'builds/third/completed.json').exists())
        self.write_input(self.root / 'third.osm')
        result = self.run_build()
        self.assertEqual(
            [(entry['id'], entry['status']) for entry in result['regions']],
            [('test', 'reused'), ('second', 'reused'), ('third', 'built')],
        )
        self.assertEqual(first, self.pointer())
        self.assertEqual(second, self.pointer('second'))

    def test_empty_region_completes_without_tiles_and_reuses(self):
        self.write_input(self.osm, empty=True)
        self.run_build()
        report = json.loads((self.attempt() / 'report.json').read_text())
        self.assertEqual(report['tile_status'], 'empty')
        self.assertEqual(report['hill_count'], 0)
        self.assertFalse((self.attempt() / 'gradients.pmtiles').exists())
        self.assertEqual(self.run_build()['regions'][0]['status'], 'reused')

    def test_missing_input_sample_preserves_other_qualifying_hills(self):
        write_osm(
            self.osm,
            {
                1: (51.5, -2.7),
                2: (51.5, -2.696),
                3: (51.5, -2.692),
                4: (51.6, -2.7),
                5: (51.6, -2.696),
                6: (51.6, -2.692),
            },
            [
                {'id': 101, 'nodes': [1, 2, 3], 'tags': {'highway': 'path'}},
                {'id': 202, 'nodes': [4, 5, 6], 'tags': {'highway': 'path'}},
            ],
        )
        config = self.load()
        attempt = self.root / 'void-build'
        attempt.mkdir()

        def missing_samples(sampler, latitudes, longitudes):
            return np.array([0, np.nan, 100, 0, 100, 200])

        with (
            patch('vertfinder_pipeline.elevation_sources.CopernicusSampler.sample', missing_samples),
            redirect_stdout(StringIO()),
        ):
            report = regional_build.run_worker(config, config['regions'][0], attempt)
        self.assertEqual(report['hill_count'], 1)
        self.assertEqual(report['valid_elevation_nodes'], 5)
        self.assertEqual(report['missing_elevation_nodes'], 1)

    def test_escaped_pointer_is_not_used_or_overwritten(self):
        self.run_build()
        pointer_path = self.root / 'builds/test/completed.json'
        pointer_path.write_text(json.dumps({**self.pointer(), 'attempt': '../../outside'}))
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertTrue(self.attempt().is_relative_to(self.root / 'builds/test/attempts'))

    def test_symlinked_region_directory_is_rejected_without_touching_target(self):
        outside = self.root / 'outside'
        outside.mkdir()
        builds = self.root / 'builds'
        builds.mkdir()
        (builds / 'test').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.run_build()
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_pointer_is_replaced_without_touching_target(self):
        self.run_build()
        pointer_path = self.root / 'builds/test/completed.json'
        original = pointer_path.read_text()
        target = self.root / 'other-pointer.json'
        target.write_text(original)
        pointer_path.unlink()
        pointer_path.symlink_to(target)
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')
        self.assertEqual(target.read_text(), original)
        self.assertFalse(pointer_path.is_symlink())

    def test_insufficient_disk_fails_before_starting_worker(self):
        self.data['min_free_disk_gib'] = 10**9
        with self.assertRaises(RuntimeError):
            self.run_build()
        self.assertFalse((self.root / 'builds/test/completed.json').exists())

    def fake_tippecanoe(self, body):
        directory = self.root / 'bin'
        directory.mkdir()
        script = directory / 'tippecanoe'
        script.write_text(
            f'#!{sys.executable}\nimport sys, os, time\n'
            'if "--version" in sys.argv:\n print("fixture tippecanoe 1")\n sys.exit(0)\n' + body
        )
        script.chmod(0o755)
        return {**os.environ, 'PATH': f'{directory}{os.pathsep}{os.environ["PATH"]}'}

    def test_failed_tile_command_preserves_failed_attempt_without_pointer(self):
        env = self.fake_tippecanoe('sys.exit(7)\n')
        self.load()
        result = subprocess.run(
            [*regional_build.cli_command('build-regions'), '--manifest', str(self.manifest)],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'builds/test/completed.json').exists())
        report = json.loads(next((self.root / 'builds/test/attempts').glob('*/report.json')).read_text())
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['stage'], 'pmtiles')

    def test_budget_failure_keeps_previous_pointer_and_parent_observations(self):
        self.run_build()
        pointer = self.pointer()
        self.data['max_rss_gib'] = 0.00001
        with self.assertRaises(RuntimeError):
            self.run_build()
        self.assertEqual(self.pointer(), pointer)
        previous = Path(pointer['attempt']).name
        reports = [
            json.loads(path.read_text())
            for path in (self.root / 'builds/test/attempts').glob('*/report.json')
            if path.parent.name != previous
        ]
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]['status'], 'failed')
        self.assertEqual(reports[0]['stop_reason'], 'rss_limit')
        self.assertNotEqual(reports[0]['exit_code'], 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(reports[0]['worker_pid'], 0)
        self.assertGreater(reports[0]['peak_rss_bytes'], 0)

    def test_concurrent_runner_is_rejected_and_sigterm_cleans_worker(self):
        marker = self.root / 'tile-child.pid'
        env = self.fake_tippecanoe(f'open({str(marker)!r}, "w").write(str(os.getpid()))\ntime.sleep(60)\n')
        self.load()
        command = regional_build.cli_command('build-regions', '--manifest', str(self.manifest))
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and time.monotonic() < deadline and child.poll() is None:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), 'worker did not reach tile generation')
            competing = subprocess.run(command, capture_output=True, text=True, env=env, timeout=5)
            self.assertNotEqual(competing.returncode, 0)
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=10)
            self.assertNotEqual(child.returncode, 0)
            report = json.loads(next((self.root / 'builds/test/attempts').glob('*/report.json')).read_text())
            self.assertEqual(report['status'], 'failed')
            self.assertFalse((self.root / 'builds/test/completed.json').exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(report['worker_pid'], 0)
            state = subprocess.run(
                ['ps', '-o', 'stat=', '-p', marker.read_text()], capture_output=True, text=True
            ).stdout.strip()
            self.assertTrue(not state or state.startswith('Z'), f'tile child still live: {state}')
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
        self.assertEqual(self.run_build()['regions'][0]['status'], 'built')

    def test_abrupt_worker_death_terminates_remaining_tool(self):
        attempt = self.root / 'crash'
        attempt.mkdir()
        marker = attempt / 'pids.json'
        script = attempt / 'crash.py'
        script.write_text(
            'import os, signal, subprocess, sys, json\n'
            'tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
            f'open({str(marker)!r}, "w").write(json.dumps({{"worker":os.getpid(),"tool":tool.pid}}))\n'
            'os.kill(os.getpid(), signal.SIGKILL)\n'
        )
        try:
            with (self.root / 'lock').open('a') as lock:
                code, _ = regional_build._run_child([sys.executable, str(script)], attempt, lock.fileno())
            self.assertEqual(code, -signal.SIGKILL)
            pids = json.loads(marker.read_text())
            deadline = time.monotonic() + 3
            while True:
                state = subprocess.run(
                    ['ps', '-o', 'stat=', '-p', str(pids['tool'])], capture_output=True, text=True
                ).stdout.strip()
                if not state or state.startswith('Z') or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            self.assertTrue(not state or state.startswith('Z'), f'tool survived worker death: {state}')
        finally:
            if marker.exists():
                with suppress(ProcessLookupError):
                    os.killpg(json.loads(marker.read_text())['worker'], signal.SIGKILL)
