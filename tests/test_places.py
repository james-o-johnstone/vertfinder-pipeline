import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path

from tests.osm_fixtures import write_osm
from vertfinder_pipeline import places


def _square(first_id, lat, lon, half):
    return {
        first_id: (lat - half, lon - half),
        first_id + 1: (lat - half, lon + half),
        first_id + 2: (lat + half, lon + half),
        first_id + 3: (lat + half, lon - half),
    }


def _ring(first_id):
    return [first_id, first_id + 1, first_id + 2, first_id + 3, first_id]


class PlacesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.db = self.dir / 'climbs.db'
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE climbs (way_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL)')
            db.executemany(
                'INSERT INTO climbs VALUES (?,?,?,?)',
                [
                    ('100_1', '', 51.45, -2.60),
                    ('200', 'Hill Road', 51.50, -2.70),
                    ('300', '', 10.0, 10.0),
                ],
            )
            db.commit()

    def annotate(self, *osm_files):
        with redirect_stdout(StringIO()):
            places.annotate_places(self.db, osm_files)
        with closing(sqlite3.connect(self.db)) as db:
            return {row[0]: row[1:] for row in db.execute('SELECT * FROM climb_places')}

    def test_records_settlement_area_and_route(self):
        nodes = {1: (51.4505, -2.6005), 2: (51.46, -2.60), 3: (51.40, -2.60)}
        nodes.update(_square(10, 51.45, -2.60, 0.01))
        nodes.update(_square(20, 51.45, -2.60, 0.002))
        nodes.update({30: (51.449, -2.60), 31: (51.451, -2.60)})
        osm = write_osm(
            self.dir / 'a.osm',
            nodes,
            [
                {'id': 10, 'nodes': _ring(10), 'tags': {'natural': 'wood', 'name': 'Big Wood'}},
                {'id': 20, 'nodes': _ring(20), 'tags': {'leisure': 'park', 'name': 'Small Park'}},
                {'id': 100, 'nodes': [30, 31], 'tags': {'highway': 'footway'}},
            ],
            node_tags={
                1: {'place': 'hamlet', 'name': 'Tiny End'},
                2: {'place': 'city', 'name': 'Bristol'},
                3: {'place': 'town', 'name': 'Faraway'},
            },
            relations=[
                {
                    'id': 1,
                    'members': [('w', 100, '')],
                    'tags': {'type': 'route', 'route': 'bicycle', 'network': 'lcn', 'name': 'Local Loop'},
                },
                {
                    'id': 2,
                    'members': [('w', 100, '')],
                    'tags': {'type': 'route', 'route': 'hiking', 'network': 'nwn', 'name': 'Cotswold Way'},
                },
                {'id': 3, 'members': [('w', 100, '')], 'tags': {'type': 'route', 'route': 'road', 'name': 'A38'}},
            ],
        )

        self.assertEqual(self.annotate(osm)['100_1'], ('Tiny End', 'Small Park', 'Cotswold Way'))

    def test_bigger_places_win_from_further_away(self):
        osm = write_osm(
            self.dir / 'a.osm',
            {1: (51.451, -2.60), 2: (51.4525, -2.60)},
            [],
            node_tags={
                1: {'place': 'hamlet', 'name': 'Tiny End'},
                2: {'place': 'town', 'name': 'Market Town'},
            },
        )

        self.assertEqual(self.annotate(osm)['100_1'], ('Market Town', None, None))

    def test_unnamed_route_uses_network_ref_and_multipolygon_areas_count(self):
        nodes = _square(10, 51.50, -2.70, 0.01)
        nodes.update({30: (51.499, -2.70), 31: (51.501, -2.70)})
        osm = write_osm(
            self.dir / 'a.osm',
            nodes,
            [
                {'id': 10, 'nodes': _ring(10)},
                {'id': 200, 'nodes': [30, 31], 'tags': {'highway': 'residential', 'name': 'Hill Road'}},
            ],
            relations=[
                {
                    'id': 1,
                    'members': [('w', 10, 'outer')],
                    'tags': {'type': 'multipolygon', 'leisure': 'common', 'name': 'Durdham Down'},
                },
                {
                    'id': 2,
                    'members': [('w', 200, '')],
                    'tags': {'type': 'route', 'route': 'bicycle', 'network': 'ncn', 'ref': '4'},
                },
            ],
        )

        self.assertEqual(self.annotate(osm)['200'], (None, 'Durdham Down', 'NCN 4'))

    def test_protected_landscapes_count_but_lesser_protected_areas_do_not(self):
        nodes = _square(10, 51.45, -2.60, 0.05)
        nodes.update(_square(20, 51.45, -2.60, 0.01))
        nodes.update(_square(30, 51.50, -2.70, 0.05))
        osm = write_osm(
            self.dir / 'a.osm',
            nodes,
            [
                {'id': 10, 'nodes': _ring(10)},
                {
                    'id': 20,
                    'nodes': _ring(20),
                    'tags': {'boundary': 'protected_area', 'protect_class': '4', 'name': 'Gorge SSSI'},
                },
                {'id': 30, 'nodes': _ring(30)},
            ],
            relations=[
                {
                    'id': 1,
                    'members': [('w', 10, 'outer')],
                    'tags': {
                        'type': 'boundary',
                        'boundary': 'protected_area',
                        'protect_class': '5',
                        'name': 'Exmoor National Park',
                    },
                },
                {
                    'id': 2,
                    'members': [('w', 30, 'outer')],
                    'tags': {
                        'type': 'multipolygon',
                        'boundary': 'protected_area',
                        'protect_class': '4',
                        'leisure': 'nature_reserve',
                        'name': 'Avon Reserve',
                    },
                },
            ],
        )

        rows = self.annotate(osm)

        self.assertEqual(rows['100_1'], (None, 'Exmoor National Park', None))
        self.assertEqual(rows['200'], (None, 'Avon Reserve', None))

    def test_national_forests_count_and_smaller_areas_inside_them_win(self):
        nodes = _square(10, 51.47, -2.65, 0.1)
        nodes.update(_square(20, 51.50, -2.70, 0.01))
        osm = write_osm(
            self.dir / 'a.osm',
            nodes,
            [
                {
                    'id': 10,
                    'nodes': _ring(10),
                    'tags': {
                        'boundary': 'protected_area',
                        'protect_class': '6',
                        'protection_title': 'National Forest',
                        'name': 'Pike National Forest',
                    },
                },
                {
                    'id': 20,
                    'nodes': _ring(20),
                    'tags': {
                        'boundary': 'protected_area',
                        'protect_class': '1b',
                        'leisure': 'nature_reserve',
                        'name': 'Lost Creek Wilderness',
                    },
                },
            ],
        )

        rows = self.annotate(osm)

        self.assertEqual(rows['100_1'], (None, 'Pike National Forest', None))
        self.assertEqual(rows['200'], (None, 'Lost Creek Wilderness', None))

    def test_combines_extracts_prefers_english_names_and_skips_climbs_with_nothing_nearby(self):
        first = write_osm(
            self.dir / 'a.osm', {1: (51.45, -2.61)}, [], node_tags={1: {'place': 'village', 'name': 'Westbury'}}
        )
        second = write_osm(
            self.dir / 'b.osm',
            {1: (51.50, -2.71)},
            [],
            node_tags={1: {'place': 'village', 'name': 'Llanfaes', 'name:en': 'Failand'}},
        )

        rows = self.annotate(first, second)

        self.assertEqual(rows, {'100_1': ('Westbury', None, None), '200': ('Failand', None, None)})


if __name__ == '__main__':
    unittest.main()
