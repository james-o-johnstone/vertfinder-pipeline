import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path

from tests.osm_fixtures import build_climbs_database
from vertfinder_pipeline import process, regional_assembly
from vertfinder_pipeline.models import Way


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
            build_climbs_database(ways, latitudes, longitudes, elevations, path)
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

    def test_traffic_evidence_survives_merge_with_legacy_region(self):
        legacy = self.database('a', [(20, 51, -2, 'A'), (30, 51, -1, 'Legacy')])
        modern = self.database('b', [(20, 51, -2, 'A')])
        evidence = [{'way_id': 20, 'tags': {'maxspeed': '60 mph', 'sidewalk': 'no'}}]
        with closing(sqlite3.connect(legacy['database'])) as db, db:
            db.execute('DROP TABLE climb_traffic_evidence')
        with closing(sqlite3.connect(modern['database'])) as db, db:
            db.execute('INSERT INTO climb_traffic_evidence VALUES (?,?)', ('20', json.dumps(evidence)))
        merged, _ = self.merge([legacy, modern])
        with closing(sqlite3.connect(merged)) as db:
            [(way_id, parts)] = db.execute('SELECT way_id, parts FROM climb_traffic_evidence').fetchall()
        self.assertEqual((way_id, json.loads(parts)), ('20', evidence))

    def test_conflicting_evidence_for_the_same_climb_is_rejected(self):
        a = self.database('a', [(20, 51, -2, 'A')])
        b = self.database('b', [(20, 51, -2, 'A')])
        for region, speed in ((a, '60 mph'), (b, '30 mph')):
            evidence = [{'way_id': 20, 'tags': {'maxspeed': speed}}]
            with closing(sqlite3.connect(region['database'])) as db, db:
                db.execute('INSERT INTO climb_traffic_evidence VALUES (?,?)', ('20', json.dumps(evidence)))
        with self.assertRaisesRegex(ValueError, 'Climb traffic evidence conflict: 20 in region b'):
            self.merge([a, b])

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
