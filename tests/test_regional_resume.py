from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pipeline import regional_build as rb
from pipeline.disk_graph import GraphStore, extract_graph
from pipeline.disk_chaining import build_chains
from tests.osm_fixtures import write_osm
from tests.test_elevation_sources import write_tile
from tests.test_disk_pipeline import database_rows


class ResumeFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.attempt = self.root / 'original'
        self.attempt.mkdir()
        self.osm = self.root / 'input.osm'
        write_osm(self.osm, {1: (51.5, -2.7), 2: (51.5, -2.696), 3: (51.5, -2.692)},
                  [{'id': 101, 'nodes': [1, 2, 3], 'tags': {'highway': 'path'}}])
        self.region = {'id': 'test', 'osm_file': str(self.osm), 'provider': 'fixture', 'extract': 'test', 'snapshot': 'local'}
        graph = self.attempt / 'graph.sqlite'
        with GraphStore(graph, min_free_disk_gib=0) as store, redirect_stdout(StringIO()):
            counts = extract_graph(self.osm, store)
            counts.update(build_chains(store))
            store.db.execute('UPDATE nodes SET elevation=0 WHERE id=1')
            store.db.commit()
        self.report = {'status': 'failed', 'stage': 'elevations', 'region': self.region,
                       'inputs': {'osm': {'sha256': rb.hash_file(self.osm)}}, 'options': rb.BUILD_OPTIONS,
                       'versions': rb.tool_versions(), 'timings_seconds': {'extract': 1, 'join': 2}, **counts}
        from pipeline.regional_resume import sampling_signature
        self.report['sampling_signature'] = sampling_signature()
        rb.atomic_json(self.attempt / 'report.json', self.report)
        rb.atomic_json(self.attempt / 'worker-input.json', {'region': self.region})
        self.checkpoint = self.root / 'checkpoint.json'

    def capture(self):
        from pipeline.regional_resume import capture_checkpoint, graph_source_hashes
        return capture_checkpoint(self.attempt, self.checkpoint, graph_source_hashes())


class CheckpointTest(ResumeFixture):
    def test_checkpoint_cannot_switch_elevation_sources(self):
        from pipeline.regional_resume import validate_checkpoint
        self.capture()
        with self.assertRaisesRegex(ValueError, 'options'):
            validate_checkpoint(self.checkpoint, self.region, options=rb.build_options('viewfinder'))

    def test_legacy_adoption_requires_pinned_equivalence_evidence(self):
        from pipeline.regional_resume import sampling_signature, validate_checkpoint
        self.capture()
        record = rb.read_json(self.checkpoint)
        self.report.pop('sampling_signature')
        rb.atomic_json(self.attempt / 'report.json', self.report)
        record['report_sha256'] = rb.hash_file(self.attempt / 'report.json')
        record['source_hashes']['pipeline/elevation_sources.py'] = '1' * 64
        record['sampling_signature'] = {k: v for k, v in sampling_signature().items()
                                        if k not in ('implementation', 'band_for', 'sampler_sample')}
        legacy = self.root / 'legacy.json'
        rb.atomic_json(legacy, record)
        record['sampling_signature'] = sampling_signature()
        rb.atomic_json(self.checkpoint, record)
        with self.assertRaisesRegex(ValueError, 'equivalence|original sampling'):
            validate_checkpoint(self.checkpoint, self.region)
        evidence = self.root / 'equivalence.json'
        rb.atomic_json(evidence, {'matches_stored_finite_heights': True, 'nodes': 262144,
                                 'batch_size': 262144, 'cache_budget_bytes': 2 * 1024 ** 3,
                                 'sampling_signature': sampling_signature()})
        record['sampling_transition'] = {'kind': 'cache-only-v1', 'checkpoint': str(legacy),
            'checkpoint_sha256': rb.hash_file(legacy), 'evidence': str(evidence), 'evidence_sha256': rb.hash_file(evidence)}
        rb.atomic_json(self.checkpoint, record)
        validate_checkpoint(self.checkpoint, self.region)
        evidence.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'evidence'):
            validate_checkpoint(self.checkpoint, self.region)

    def test_changed_decoder_or_wrapper_rejects_stored_heights(self):
        from pipeline import elevation_sources
        from pipeline.regional_resume import validate_checkpoint
        self.capture()
        original_band = elevation_sources._TileStore.band_for
        original_sample = elevation_sources.CopernicusSampler.sample
        def changed_band(store, path):
            return original_band(store, path) + 1
        def changed_sample(sampler, lat, lon):
            return original_sample(sampler, lat, lon) + 1
        for owner, name, changed in ((elevation_sources._TileStore, 'band_for', changed_band),
                                      (elevation_sources.CopernicusSampler, 'sample', changed_sample)):
            with self.subTest(method=name), patch.object(owner, name, changed):
                with self.assertRaisesRegex(ValueError, 'math|sampling'):
                    validate_checkpoint(self.checkpoint, self.region)

    def test_checkpoint_can_follow_an_interrupted_continuation(self):
        from pipeline.regional_resume import validate_checkpoint
        resumed_region = {**self.region, 'resume_from': str(self.root / 'earlier-checkpoint.json')}
        rb.atomic_json(self.attempt / 'report.json', {**self.report, 'region': resumed_region})
        rb.atomic_json(self.attempt / 'worker-input.json', {'region': resumed_region})
        self.capture()
        record, _ = validate_checkpoint(self.checkpoint, {**self.region, 'resume_from': str(self.checkpoint)})
        self.assertEqual(record['valid_elevation_nodes'], 1)

    def test_restore_preserves_original_after_destination_mutation(self):
        from pipeline.regional_resume import restore_checkpoint
        self.capture()
        original = rb.hash_file(self.attempt / 'graph.sqlite')
        result = restore_checkpoint(self.checkpoint, self.region, self.root / 'restored.sqlite', min_free_disk_gib=0)
        with closing(sqlite3.connect(self.root / 'restored.sqlite')) as db:
            self.assertEqual(db.execute('SELECT id,elevation FROM nodes ORDER BY id').fetchall(), [(1, 0), (2, None), (3, None)])
            db.execute('UPDATE nodes SET elevation=100 WHERE id=2')
            db.commit()
        self.assertEqual(rb.hash_file(self.attempt / 'graph.sqlite'), original)
        self.assertEqual(result['input_ways'], 1)
        self.assertEqual(result['joined_ways'], 1)
        self.assertEqual(result['reused_elevation_nodes_at_checkpoint'], 1)

    def test_rejects_changed_graph_without_mutating_original(self):
        from pipeline.regional_resume import restore_checkpoint
        self.capture()
        with closing(sqlite3.connect(self.attempt / 'graph.sqlite')) as db:
            db.execute('UPDATE nodes SET elevation=50 WHERE id=1')
            db.commit()
        original = rb.hash_file(self.attempt / 'graph.sqlite')
        with self.assertRaisesRegex(ValueError, 'graph.*digest|graph.*hash'):
            restore_checkpoint(self.checkpoint, self.region, self.root / 'restored.sqlite', min_free_disk_gib=0)
        self.assertEqual(rb.hash_file(self.attempt / 'graph.sqlite'), original)

    def test_rejects_report_input_source_math_and_option_mismatches(self):
        from pipeline.regional_resume import validate_checkpoint
        self.capture()
        baseline = self.checkpoint.read_bytes()
        for field, value in (
            ('source_hashes', {'pipeline/process.py': '0' * 64}),
            ('sampling_signature', {}), ('report_sha256', '0' * 64),
            ('request_sha256', '0' * 64), ('status', 'capturing'),
        ):
            record = json.loads(baseline)
            record[field] = value
            rb.atomic_json(self.checkpoint, record)
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_checkpoint(self.checkpoint, self.region)
        self.checkpoint.write_bytes(baseline)
        self.osm.write_text(self.osm.read_text().replace('id="101"', 'id="102"'))
        with self.assertRaisesRegex(ValueError, 'input'):
            validate_checkpoint(self.checkpoint, self.region)

    def test_rejects_incomplete_stages_and_incompatible_options(self):
        for change in ({'stage': 'join'}, {'timings_seconds': {'extract': 1}},
                       {'options': {**rb.BUILD_OPTIONS, 'min_dist_m': 201}}):
            rb.atomic_json(self.attempt / 'report.json', {**self.report, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.capture()

    def test_destination_alias_is_rejected(self):
        from pipeline.regional_resume import restore_checkpoint
        self.capture()
        with self.assertRaises(ValueError):
            restore_checkpoint(self.checkpoint, self.region, self.attempt / 'graph.sqlite', min_free_disk_gib=0)


class WorkerContinuationTest(ResumeFixture):
    def test_worker_reuses_graph_and_matches_fresh_build(self):
        from pipeline import elevation_sources
        cache = self.root / 'cache'
        cache.mkdir()
        write_tile(cache, values=((0, 30000), (0, 30000)))
        first_height = float(elevation_sources.CopernicusSampler(cache).sample([51.5], [-2.7])[0])
        with closing(sqlite3.connect(self.attempt / 'graph.sqlite')) as db:
            db.execute('UPDATE nodes SET elevation=? WHERE id=1', (first_height,))
            db.commit()
        self.capture()
        original = rb.hash_file(self.attempt / 'graph.sqlite')
        region = {**self.region, 'resume_from': str(self.checkpoint)}
        config = {'version': 1, 'output_root': str(self.root / 'builds'), 'elevation_cache': str(cache),
                  'elevation_source': 'copernicus',
                  'min_free_disk_gib': 0, 'max_rss_gib': 6, 'regions': [region]}
        restored = self.root / 'resumed'
        restored.mkdir()
        with patch('pipeline.disk_graph.extract_graph', side_effect=AssertionError('extraction rerun')), \
             patch('pipeline.disk_chaining.build_chains', side_effect=AssertionError('joining rerun')), redirect_stdout(StringIO()):
            report = rb.run_worker(config, region, restored)
        self.assertEqual(report['reused_elevation_nodes'], 1)
        self.assertEqual(report['sampled_elevation_nodes'], 2)
        self.assertEqual(report['resumed_timings_seconds'], {'extract': 1, 'join': 2})
        self.assertEqual(rb.hash_file(self.attempt / 'graph.sqlite'), original)
        fresh = self.root / 'fresh'
        fresh.mkdir()
        with redirect_stdout(StringIO()):
            rb.run_worker(config, self.region, fresh)
        self.assertEqual(database_rows(restored / 'climbs.db'), database_rows(fresh / 'climbs.db'))
