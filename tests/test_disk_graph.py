import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tests.osm_fixtures import build_climbs_database, chain_ways, extract_ways, write_osm
from vertfinder_pipeline.process import sub_way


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
            coordinates = {
                row[0]: row[1:]
                for row in store.db.execute('SELECT id,latitude,longitude FROM nodes WHERE latitude IS NOT NULL')
            }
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
        self.assertEqual([way['id'] for way in result], [100, 101])
        self.assertEqual(
            [part['tags'] for way in result for part in way['source_parts']],
            [{'highway': 'path', 'name': 'Coast'}, {'highway': 'steps'}],
        )
        self.assertEqual([coordinates[n] for n in result[0]['nodes']], [(50, -5), (50, -4.999)])
        self.assertEqual(list(result[1]['nodes']), [9000000002, 9000000003])

    def test_separately_mapped_pavement_is_a_road_with_a_pavement(self):
        _, ways, _ = self.extract(
            {1: (50, -5), 2: (50, -4.999)},
            [{'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'footway', 'footway': 'sidewalk'}}],
        )
        self.assertEqual((ways[0]['highway'], ways[0]['pavement']), ('sidewalk', True))
        self.assertEqual(ways[0]['source_parts'][0]['tags']['highway'], 'sidewalk')

    def test_traffic_evidence_follows_the_retained_source_parts(self):
        tags = [
            {'maxspeed': '60 mph', 'sidewalk': 'no', 'shoulder': 'no'},
            {
                'maxspeed:forward': '30 mph',
                'sidewalk:left': 'separate',
                'maxspeed:conditional': '20 mph @ (22:00-06:00)',
            },
            {'motor_vehicle': 'destination'},
        ]
        write_osm(
            self.path,
            {i: (50, -5 + i * 0.004) for i in range(1, 5)},
            [
                {
                    'id': i,
                    'nodes': [i, i + 1],
                    'tags': {'highway': 'tertiary', 'name': 'Hill Road', **evidence},
                }
                for i, evidence in enumerate(tags, 1)
            ],
        )
        ways, latitudes, longitudes = extract_ways(self.path)
        (chain,) = chain_ways(ways)
        parts = chain['source_parts']
        # Retain two parts, irrespective of how the chain was oriented.
        start, end = (
            min(p['start'] for p in parts if p['way_id'] in (1, 2)),
            max(p['end'] for p in parts if p['way_id'] in (1, 2)),
        )
        trimmed = sub_way(chain, 'trimmed', start, end)
        path = self.root / 'climbs.db'
        build_climbs_database([trimmed, chain], latitudes, longitudes, [0, 30, 60, 90], path)

        with closing(sqlite3.connect(path)) as db:
            rows = dict(db.execute('SELECT way_id, parts FROM climb_traffic_evidence'))
        full = json.loads(rows[str(chain['id'])])
        child = json.loads(rows['trimmed'])
        self.assertEqual(
            {part['way_id']: part['tags'] for part in full},
            {i: {'highway': 'tertiary', **evidence} for i, evidence in enumerate(tags, 1)},
        )
        self.assertEqual(
            child,
            [
                {**part, 'start': part['start'] - start, 'end': part['end'] - start}
                for part in full
                if part['way_id'] in (1, 2)
            ],
        )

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
            bbox=(-6, 49, -4, 51),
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

    def test_duplicate_ways_with_conflicting_traffic_tags_are_rejected(self):
        ways = [
            {'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'tertiary', 'maxspeed': speed}}
            for speed in ('30 mph', '60 mph')
        ]
        with self.assertRaisesRegex(ValueError, 'conflicting source way 10'):
            self.extract({1: (50, -5), 2: (50, -4.999)}, ways)

    def test_exact_duplicates_are_deduplicated(self):
        way = {'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'steps'}}
        counts, ways, _ = self.extract({1: (50, -5), 2: (50, -4.999)}, [way, way])
        self.assertEqual(counts['input_ways'], 1)
        self.assertEqual(len(ways), 1)
