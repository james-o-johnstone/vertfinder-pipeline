import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import osmium

from tests.osm_fixtures import Collector, rectangle
from vertfinder_pipeline import files, osm_extract
from vertfinder_pipeline.osm_acquisition import osm_timestamp_or_none

TIMESTAMP = '2026-10-14T20:21:12Z'


def write_pbf(path, nodes, ways, timestamp=TIMESTAMP):
    header = osmium.io.Header()
    if timestamp is not None:
        header.set('osmosis_replication_timestamp', timestamp)
    with osmium.SimpleWriter(str(path), header=header) as writer:
        for identifier, (lat, lon) in nodes.items():
            writer.add_node(osmium.osm.mutable.Node(id=identifier, version=1, location=(lon, lat)))
        for identifier, references, tags in ways:
            writer.add_way(osmium.osm.mutable.Way(id=identifier, version=1, nodes=references, tags=tags))


class OsmExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source.osm.pbf'
        self.output = self.root / 'prepared.osm.pbf'
        self.nodes = {1: (0, -2), 2: (0, 2), 3: (0, 0), 4: (0, 0.1), 5: (1, 1), 6: (2, 2), 7: (3, 3), 8: (4, 4)}
        self.ways = [
            (101, [1, 2], {'highway': 'path', 'name': 'Crossing', 'bridge': 'yes'}),
            (102, [3, 4], {'highway': 'footway'}),
            (103, [5, 6], {'highway': 'path'}),
            (104, [7, 8], {'highway': 'path'}),
        ]
        write_pbf(self.source, self.nodes, self.ways)
        self.coverage = rectangle(-1, -1, 1, 1)
        self.coverage['coordinates'].append(rectangle(-0.2, -0.2, 0.2, 0.2)['coordinates'][0])

    def prepare(self, sources=None, timestamp=TIMESTAMP):
        return osm_extract.prepare_osm_extract(
            sources or [self.source],
            self.output,
            self.coverage,
            context_degrees=0,
            expected_timestamp=timestamp,
            min_free_disk_gib=0,
        )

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
        write_pbf(other, {1: (0.01, -2), 9: (0, 2)}, [(105, [1, 9], {'highway': 'path'})])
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

    def test_rerun_overwrites_previous_output_without_sidecars(self):
        self.prepare()
        self.source.unlink()
        write_pbf(self.source, self.nodes, [(103, [5, 6], {'highway': 'path', 'name': 'Changed'})])
        report = self.prepare()
        self.assertEqual(report['status'], 'completed')
        self.assertNotIn('fingerprint', report)
        self.assertNotIn('report_sha256', report)
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(data.ways[103]['tags']['name'], 'Changed')
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['prepared.osm.pbf', 'source.osm.pbf'])

    def test_sources_without_header_timestamp_write_output_without_one(self):
        self.source.unlink()
        write_pbf(self.source, self.nodes, self.ways, timestamp=None)
        report = self.prepare(timestamp=None)
        self.assertIsNone(report['osm_timestamp'])
        self.assertIsNone(osm_timestamp_or_none(self.output))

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

    def test_source_replaced_between_header_and_hash_cannot_forge_snapshot(self):
        replacement = self.root / 'replacement.osm.pbf'
        write_pbf(replacement, self.nodes, self.ways, timestamp='2026-10-13T20:21:12Z')
        real_hash = files.hash_file
        changed = False

        def replace_source(path):
            nonlocal changed
            if Path(path) == self.source and not changed:
                changed = True
                replacement.replace(self.source)
            return real_hash(path)

        with patch.object(osm_extract, 'hash_file', side_effect=replace_source):
            with self.assertRaisesRegex(ValueError, 'timestamp'):
                self.prepare()
        self.assertTrue(changed)
        self.assertFalse(self.output.exists())

    def test_self_intersecting_coverage_is_rejected(self):
        self.coverage = {'type': 'Polygon', 'coordinates': [[[-1, -1], [1, 1], [1, -1], [-1, 1], [-1, -1]]]}
        with self.assertRaisesRegex(ValueError, 'valid polygon'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_invalid_feature_collection_member_is_rejected(self):
        bowtie = {'type': 'Polygon', 'coordinates': [[[-1, -1], [1, 1], [1, -1], [-1, 1], [-1, -1]]]}
        self.coverage = {
            'type': 'FeatureCollection',
            'features': [
                {'type': 'Feature', 'properties': {}, 'geometry': rectangle(-1, -1, 1, 1)},
                {'type': 'Feature', 'properties': {}, 'geometry': bowtie},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'valid polygon'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_feature_collection_coverage_unions_its_features(self):
        self.coverage = {
            'type': 'FeatureCollection',
            'features': [
                {'type': 'Feature', 'properties': {}, 'geometry': rectangle(-1, -1, -0.5, 1)},
                {'type': 'Feature', 'properties': {}, 'geometry': rectangle(0.5, 0.5, 2.5, 2.5)},
            ],
        }
        self.prepare()
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(set(data.ways), {101, 103})

    def test_context_buffer_adds_nearby_ways(self):
        self.coverage = rectangle(-1, -1, 0.9, 0.9)
        osm_extract.prepare_osm_extract(
            [self.source], self.output, self.coverage, context_degrees=0.2, min_free_disk_gib=0
        )
        data = Collector()
        data.apply_file(self.output)
        self.assertEqual(set(data.ways), {101, 102, 103})
