import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

import osmium
from pipeline import launch_extract
from tests.test_coverage_geometry import rectangle
from tests.osm_fixtures import Collector


TIMESTAMP = '2026-10-14T20:21:12Z'


def write_pbf(path, nodes, ways, timestamp=TIMESTAMP):
    header = osmium.io.Header()
    header.set('osmosis_replication_timestamp', timestamp)
    with osmium.SimpleWriter(str(path), header=header) as writer:
        for identifier, (lat, lon) in nodes.items():
            writer.add_node(osmium.osm.mutable.Node(id=identifier, version=1, location=(lon, lat)))
        for identifier, references, tags in ways:
            writer.add_way(osmium.osm.mutable.Way(id=identifier, version=1, nodes=references, tags=tags))


class LaunchExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source.osm.pbf'
        self.output = self.root / 'prepared.osm.pbf'
        self.nodes = {1: (0, -2), 2: (0, 2), 3: (0, 0), 4: (0, .1),
                      5: (1, 1), 6: (2, 2), 7: (3, 3), 8: (4, 4)}
        self.ways = [(101, [1, 2], {'highway': 'path', 'name': 'Crossing', 'bridge': 'yes'}),
                     (102, [3, 4], {'highway': 'footway'}),
                     (103, [5, 6], {'highway': 'path'}),
                     (104, [7, 8], {'highway': 'path'})]
        write_pbf(self.source, self.nodes, self.ways)
        self.coverage = rectangle(-1, -1, 1, 1)
        self.coverage['coordinates'].append(rectangle(-.2, -.2, .2, .2)['coordinates'][0])

    def prepare(self, sources=None, timestamp=TIMESTAMP):
        return launch_extract.prepare_launch_extract(sources or [self.source], self.output, self.coverage,
                                                     context_degrees=0, expected_timestamp=timestamp,
                                                     min_free_disk_gib=0)

    def test_crossing_without_inside_vertex_is_whole_and_hole_is_excluded(self):
        report = self.prepare()
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(set(data.ways), {101, 103})
        self.assertEqual(set(data.nodes), {1, 2, 5, 6})
        self.assertEqual(data.ways[101]['nodes'], [1, 2])
        self.assertEqual(data.ways[101]['tags'], {'highway': 'path', 'name': 'Crossing', 'bridge': 'yes'})
        self.assertEqual(report['selected_ways'], 2)
        self.assertEqual(report['written_nodes'], 4)
        self.assertEqual(report['osm_timestamp'], TIMESTAMP)
        self.assertFalse(list(self.root.glob('*.idx')))

    def test_identical_duplicate_source_objects_are_written_once(self):
        other = self.root / 'other.osm.pbf'
        other.write_bytes(self.source.read_bytes())
        report = self.prepare([self.source, other])
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(len(data.ways), 2)
        self.assertEqual(report['duplicate_selected_ways'], 2)

    def test_conflicting_way_copy_never_promotes_output(self):
        other = self.root / 'other.osm.pbf'
        ways = [(101, [1, 2], {'highway': 'path', 'name': 'Changed'})]
        write_pbf(other, self.nodes, ways)
        with self.assertRaisesRegex(ValueError, '[Cc]onflict.*101'):
            self.prepare([self.source, other])
        self.assertFalse(self.output.exists())

    def test_non_highway_conflicting_copy_is_not_hidden_by_selection(self):
        other = self.root / 'other.osm.pbf'
        write_pbf(other, self.nodes, [(101, [1, 2], {'landuse': 'forest'})])
        with self.assertRaisesRegex(ValueError, '[Cc]onflict.*101'):
            self.prepare([self.source, other])
        self.assertFalse(self.output.exists())

    def test_conflicting_shared_node_never_promotes_output(self):
        other = self.root / 'other.osm.pbf'
        write_pbf(other, {1: (.01, -2), 9: (0, 2)}, [(105, [1, 9], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, '[Cc]onflict.*node.*1'):
            self.prepare([self.source, other])
        self.assertFalse(self.output.exists())

    def test_missing_reference_and_mismatched_timestamp_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            self.prepare(timestamp='2026-10-13T20:21:12Z')
        self.source.unlink()
        write_pbf(self.source, {1: (0, 0)}, [(101, [1, 99], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, '[Rr]eference'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_reuse_revalidates_source_and_output_content(self):
        self.prepare()
        original = self.output.read_bytes()
        self.assertEqual(self.prepare()['status'], 'reused')
        self.output.write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.output.read_bytes(), b'corrupt')
        self.output.write_bytes(original)
        self.source.unlink()
        write_pbf(self.source, self.nodes, [(101, [1, 2], {'highway': 'path', 'name': 'Changed'})])
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.output.read_bytes(), original)

    def test_alias_and_unsorted_input_are_rejected(self):
        self.output.hardlink_to(self.source)
        before = self.source.read_bytes()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.source.read_bytes(), before)
        self.output.unlink()
        self.source.unlink()
        write_pbf(self.source, {2: (0, 2), 1: (0, -2)}, [(101, [1, 2], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, '[Ss]ort'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_coverage_change_during_reuse_validation_is_rejected(self):
        polygon = self.root / 'coverage.json'
        polygon.write_text(json.dumps(self.coverage))
        launch_extract.prepare_launch_extract([self.source], self.output, polygon, 0, TIMESTAMP, 0)
        real_hash = launch_extract.hash_file
        changed = False

        def change_coverage(path):
            nonlocal changed
            if Path(path) == self.source and not changed:
                changed = True
                polygon.write_text(json.dumps(rectangle(10, 10, 11, 11)))
            return real_hash(path)

        with patch.object(launch_extract, 'hash_file', side_effect=change_coverage):
            with self.assertRaisesRegex(ValueError, '[Cc]overage.*changed'):
                launch_extract.prepare_launch_extract([self.source], self.output, polygon, 0, TIMESTAMP, 0)

    def test_report_only_provenance_and_count_corruption_is_rejected(self):
        self.prepare()
        report_path = self.output.with_name(self.output.name + '.report.json')
        original = json.loads(report_path.read_text())
        for field, value in [('sources', {'wrong': '0' * 64}), ('osm_timestamp', '1900-01-01T00:00:00Z'),
                             ('coverage', rectangle(10, 10, 11, 11)), ('selected_ways', 999999),
                             ('context_degrees', 50), ('written_nodes', 999999)]:
            with self.subTest(field=field):
                report_path.write_text(json.dumps({**original, field: value}))
                with self.assertRaisesRegex(ValueError, 'corrupt|report|provenance'):
                    self.prepare()
        report_path.write_text(json.dumps(original))
        self.assertEqual(self.prepare()['status'], 'reused')

    def test_source_replaced_between_header_and_hash_cannot_forge_snapshot(self):
        replacement = self.root / 'replacement.osm.pbf'
        write_pbf(replacement, self.nodes, self.ways, timestamp='2026-10-13T20:21:12Z')
        real_hash = launch_extract.hash_file
        changed = False

        def replace_source(path):
            nonlocal changed
            if Path(path) == self.source and not changed:
                changed = True
                replacement.replace(self.source)
            return real_hash(path)

        with patch.object(launch_extract, 'hash_file', side_effect=replace_source):
            with self.assertRaisesRegex(ValueError, 'timestamp'):
                self.prepare()
        self.assertTrue(changed)
        self.assertFalse(self.output.exists())
