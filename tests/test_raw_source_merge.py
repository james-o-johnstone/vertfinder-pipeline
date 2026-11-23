import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.osm_fixtures import Collector
from tests.test_coverage_geometry import rectangle
from tests.test_osm_extract import TIMESTAMP, write_pbf
from vertfinder_pipeline import osm_extract, regional_build


class RawSourceMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source.osm.pbf'
        self.output = self.root / 'merged.osm.pbf'
        self.nodes = {1: (0, -2), 2: (0, 2), 3: (0, 0), 4: (0, 0.1), 5: (1, 1), 6: (2, 2), 7: (3, 3), 8: (4, 4)}
        self.ways = [
            (101, [1, 2], {'highway': 'path', 'name': 'Crossing'}),
            (102, [3, 4], {'highway': 'footway'}),
            (103, [5, 6], {'highway': 'steps'}),
            (104, [7, 8], {'highway': 'path'}),
        ]
        write_pbf(self.source, self.nodes, self.ways)

    def prepare(self, sources=None, **options):
        return osm_extract.prepare_osm_extract(
            sources or [self.source],
            self.output,
            expected_timestamp=TIMESTAMP,
            min_free_disk_gib=0,
            all_highways=True,
            **options,
        )

    def test_raw_union_retains_all_highways_and_references_without_location_index(self):
        with patch('osmium.index.create_map', side_effect=AssertionError('Raw merge created a location index')):
            report = self.prepare()
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(set(data.ways), {101, 102, 103, 104})
        self.assertEqual(set(data.nodes), set(range(1, 9)))
        self.assertEqual(data.ways[103]['tags'], {'highway': 'steps'})
        self.assertEqual(report['selection_mode'], 'all_highways')
        self.assertIsNone(report['coverage'])
        self.assertEqual(report['context_degrees'], 0)
        self.assertEqual(report['coverage_status'], 'not_declared')
        self.assertEqual(report['selected_ways'], 4)

    def test_identical_sources_deduplicate_and_verify_reuse(self):
        other = self.root / 'other.osm.pbf'
        other.write_bytes(self.source.read_bytes())
        report = self.prepare([self.source, other])
        self.assertEqual(report['duplicate_selected_ways'], 4)
        self.assertEqual(self.prepare([self.source, other])['status'], 'reused')
        path = self.output.with_name(self.output.name + '.report.json')
        report['written_nodes'] = 999
        path.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            self.prepare([self.source, other])

    def test_conflicting_node_copy_is_detected_without_geometry_lookup(self):
        other = self.root / 'other.osm.pbf'
        write_pbf(other, {**self.nodes, 1: (0.01, -2)}, self.ways)
        with self.assertRaisesRegex(ValueError, '[Cc]onflict.*node.*1'):
            self.prepare([self.source, other])
        self.assertFalse(self.output.exists())

    def test_conflicting_way_copy_and_missing_reference_are_rejected(self):
        other = self.root / 'other.osm.pbf'
        write_pbf(other, self.nodes, [(101, [1, 2], {'highway': 'footway'})])
        with self.assertRaisesRegex(ValueError, '[Cc]onflict.*101'):
            self.prepare([self.source, other])
        self.source.unlink()
        write_pbf(self.source, {1: (0, 0)}, [(101, [1, 99], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, '[Rr]eference'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_polygon_or_nonzero_context_cannot_be_combined_with_raw_mode(self):
        for options in ({'coverage': rectangle(-1, -1, 1, 1)}, {'context_degrees': 0.05}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.prepare(**options)
        self.assertFalse(self.output.exists())

    def test_recipe_edit_during_extraction_cannot_promote_output(self):
        original = regional_build.hash_file
        source_reads = 0
        changed = False

        def hash_recipe(path):
            nonlocal source_reads, changed
            digest = original(path)
            if Path(path) == self.source:
                source_reads += 1
                if source_reads == 2:
                    changed = True
            if changed and Path(path).name == 'osm_extract.py':
                return 'f' * 64
            return digest

        with patch('vertfinder_pipeline.osm_extract.hash_file', side_effect=hash_recipe):
            with self.assertRaisesRegex(ValueError, '[Pp]roducer|recipe'):
                self.prepare()
        self.assertFalse(self.output.exists())
