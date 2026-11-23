import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from tests.osm_fixtures import write_osm
from vertfinder_pipeline import process


class DiskExtractionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / 'input.osm'

    def extract(self, nodes, ways, batch_size=4096, bbox=None):
        from vertfinder_pipeline.disk_graph import GraphStore, extract_graph

        write_osm(self.path, nodes, ways)
        with GraphStore(self.root / f'graph-{batch_size}.db', batch_size=batch_size, min_free_disk_gib=0) as store:
            counts = extract_graph(self.path, store, bbox=bbox)
            result = list(store.iter_source_ways())
            coordinates = {row[0]: row[1:] for batch in store.iter_node_batches() for row in batch}
        return counts, result, coordinates

    def test_extraction_matches_reference_by_osm_identity(self):
        nodes = {9000000001: (50, -5), 9000000002: (50, -4.999), 9000000003: (50, -4.999), 9000000004: (50, -4.998)}
        ways = [
            {'id': 100, 'nodes': [9000000001, 9000000002], 'tags': {'highway': 'path', 'name': 'Coast'}},
            {'id': 101, 'nodes': [9000000002, 9000000003], 'tags': {'highway': 'steps'}},
            {'id': 102, 'nodes': [9000000003, 9000000004], 'tags': {'highway': 'steps', 'foot': 'no'}},
        ]
        counts, result, coordinates = self.extract(nodes, ways)
        self.assertEqual(counts, {'input_ways': 2, 'unique_nodes': 3})
        with redirect_stdout(StringIO()):
            expected, lat, lon = process.extract_ways(self.path)
        for got, want in zip(result, expected, strict=True):
            self.assertEqual(got['source_parts'], want['source_parts'])
            self.assertEqual([coordinates[n] for n in got['nodes']], [(lat[n], lon[n]) for n in want['nodes']])
        self.assertEqual(list(result[1]['nodes']), [9000000002, 9000000003])

    def test_separately_mapped_pavement_is_a_road_with_a_pavement(self):
        _, ways, _ = self.extract(
            {1: (50, -5), 2: (50, -4.999)},
            [{'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'footway', 'footway': 'sidewalk'}}],
        )
        self.assertEqual((ways[0]['highway'], ways[0]['pavement']), ('sidewalk', True))
        self.assertEqual(ways[0]['source_parts'][0]['tags']['highway'], 'sidewalk')

    def test_missing_node_splits_source_ranges(self):
        _, ways, _ = self.extract(
            {1: (50, -5), 3: (50, -4.998), 4: (50, -4.997)},
            [{'id': 10, 'nodes': [1, 2, 3, 4], 'tags': {'highway': 'path'}}],
        )
        self.assertEqual(list(ways[0]['nodes']), [1, 3, 4])
        self.assertEqual(
            [(p['start'], p['end'], p['source_start'], p['source_end']) for p in ways[0]['source_parts']],
            [(1, 2, 2, 3)],
        )

    def test_tiny_batches_match_large_batches(self):
        nodes = {n: (50, -5 + n * 0.001) for n in range(1, 8)}
        ways = [{'id': n, 'nodes': [n, n + 1], 'tags': {'highway': 'path'}} for n in range(1, 7)]
        self.assertEqual(self.extract(nodes, ways, 1), self.extract(nodes, ways, 4096))

    def test_bbox_gap_preserves_source_ordinals(self):
        _, ways, _ = self.extract(
            {1: (50, -5), 2: (60, -5), 3: (50, -4.998), 4: (50, -4.997)},
            [{'id': 10, 'nodes': [1, 2, 3, 4], 'tags': {'highway': 'path'}}],
            bbox=(49, -6, 51, -4),
        )
        self.assertEqual([(p['source_start'], p['source_end']) for p in ways[0]['source_parts']], [(2, 3)])

    def test_conflicting_node_or_way_copy_is_rejected(self):
        for copies, message in (
            (
                [
                    {'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'path'}},
                    {'id': 10, 'nodes': [1, 3], 'tags': {'highway': 'path'}},
                ],
                'conflict',
            ),
        ):
            with self.assertRaisesRegex(ValueError, message):
                self.extract({1: (50, -5), 2: (50, -4.999), 3: (50, -4.998)}, copies)

    def test_exact_duplicates_are_deduplicated(self):
        way = {'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'steps'}}
        counts, ways, _ = self.extract({1: (50, -5), 2: (50, -4.999)}, [way, way])
        self.assertEqual(counts['input_ways'], 1)
        self.assertEqual(len(ways), 1)
