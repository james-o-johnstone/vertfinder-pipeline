import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tests.osm_fixtures import write_osm
from vertfinder_pipeline import hubs
from vertfinder_pipeline.hubs import Climb

KM_LAT = 1 / 111.195


def climb(highway='residential', dist_m=500.0, avg_grad=8.0, pavement=False, way_id='1'):
    return Climb(
        way_id=way_id, highway=highway, pavement=pavement, dist_m=dist_m, avg_grad=avg_grad, lat=51.0, lon=-2.0
    )


def create_climbs_db(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE climbs (way_id TEXT PRIMARY KEY, name TEXT, highway TEXT, dist_m REAL,
                  avg_grad REAL, pavement INTEGER NOT NULL, lat REAL, lon REAL, gap_dist_m REAL NOT NULL,
                  has_steps INTEGER NOT NULL)""")
    db.execute('CREATE VIRTUAL TABLE climbs_rtree USING rtree(id, min_lat, max_lat, min_lon, max_lon)')
    return db


def add(db, way_id, highway, dist_m, avg_grad, lat, lon, pavement=0, steps=0, name=''):
    cur = db.execute(
        'INSERT INTO climbs VALUES (?,?,?,?,?,?,?,?,?,?)',
        (way_id, name, highway, dist_m, avg_grad, pavement, lat, lon, dist_m, steps),
    )
    db.execute('INSERT INTO climbs_rtree VALUES (?,?,?,?,?)', (cur.lastrowid, lat, lat, lon, lon))


class SelectionTest(unittest.TestCase):
    def test_filter_rules(self):
        rejected = [
            climb(dist_m=280, avg_grad=5),
            climb(highway='service'),
            climb(highway='road'),
            climb(highway='sidewalk', pavement=True),
            climb(highway='primary'),
            climb(highway='footway', avg_grad=26),
            climb(highway='steps', avg_grad=40),
        ]
        accepted = [
            climb(highway='primary', pavement=True),
            climb(highway='residential', dist_m=200, avg_grad=7.5),
        ]
        self.assertEqual([hubs.passes_filter(c) for c in rejected], [False] * len(rejected))
        self.assertEqual([hubs.passes_filter(c) for c in accepted], [True] * len(accepted))

    def test_sections(self):
        self.assertEqual(hubs.climb_section(climb(highway='steps')), 'trail')
        self.assertEqual(hubs.climb_section(climb(highway='track')), 'trail')
        self.assertEqual(hubs.climb_section(climb(highway='residential', pavement=True)), 'pavement')
        self.assertEqual(hubs.climb_section(climb(highway='tertiary')), 'road')

    def test_ranks_by_hardness(self):
        steady = climb(dist_m=900, avg_grad=8, way_id='steady')
        drag = climb(dist_m=1500, avg_grad=5, way_id='drag')
        ramp = climb(dist_m=250, avg_grad=12, way_id='ramp')
        self.assertAlmostEqual(hubs.gain_m(steady), 72)
        self.assertAlmostEqual(hubs.hardness(steady), 5.76)
        picks = hubs.pick_sections([drag, ramp, steady])
        self.assertEqual(picks, {'road': ['steady', 'drag', 'ramp']})

    def test_top_five_and_small_sections_omitted(self):
        roads = [climb(dist_m=500 + i, way_id=f'r{i}') for i in range(7)]
        trails = [climb(highway='path', way_id=f't{i}') for i in range(2)]
        picks = hubs.pick_sections(roads + trails)
        self.assertEqual(picks, {'road': ['r6', 'r5', 'r4', 'r3', 'r2']})

    def test_climbs_within_radius(self):
        path = Path(tempfile.mkdtemp()) / 'climbs.db'
        with closing(create_climbs_db(path)) as db:
            add(db, 'far', 'residential', 500, 8, 51.0 + 9.5 * KM_LAT, -2.0)
            add(db, 'flat', 'residential', 500, 2, 51.0, -2.0)
            db.commit()
            self.assertEqual([c.way_id for c in hubs.climbs_within(db, 51.0, -2.0, 10)], ['far'])
            self.assertEqual(hubs.climbs_within(db, 51.0, -2.0, 6), [])


def place_nodes(*places):
    nodes, tags = {}, {}
    for i, (lat, lon, node_tags) in enumerate(places, start=1):
        nodes[i] = (lat, lon)
        tags[i] = node_tags
    return nodes, tags


class CandidateTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def osm(self, name, *places):
        nodes, tags = place_nodes(*places)
        return write_osm(self.dir / name, nodes, [], node_tags=tags)

    def candidate(self, place, population, wikidata=None, osm_id=1):
        return hubs.Candidate(
            osm_id=osm_id,
            name='X',
            place=place,
            population=population,
            wikidata=wikidata,
            lat=51.0,
            lon=-2.0,
            region='r',
        )

    def test_parse_population(self):
        self.assertEqual(hubs.parse_population('12,345'), 12345)
        self.assertEqual(hubs.parse_population('c. 5000'), 5000)
        self.assertEqual(hubs.parse_population('5000;6000'), 5000)
        self.assertIsNone(hubs.parse_population('unknown'))
        self.assertIsNone(hubs.parse_population(None))

    def test_reads_place_nodes(self):
        path = self.osm(
            'fixture.osm',
            (51.45, -2.59, {'place': 'city', 'name': 'Bristol', 'population': '472400'}),
            (51.38, -2.36, {'place': 'town', 'name': 'Bath'}),
            (40.65, -73.95, {'place': 'suburb', 'name': 'Brooklyn', 'population': '2736074'}),
            (51.40, -2.50, {'place': 'village', 'name': 'Keynsham'}),
            (35.68, 139.69, {'place': 'city', 'name': '東京', 'name:en': 'Tokyo', 'wikidata': 'Q1490'}),
        )
        found = {c.name: c for c in hubs.read_candidates([path])}
        self.assertEqual(sorted(found), ['Bath', 'Bristol', 'Brooklyn', 'Tokyo'])
        self.assertEqual(found['Bristol'].population, 472400)
        self.assertEqual(found['Tokyo'].wikidata, 'Q1490')
        self.assertEqual({c.region for c in found.values()}, {'fixture'})

    def test_dedupes_nodes_across_extracts(self):
        node = (46.2, 6.1, {'place': 'city', 'name': 'Genève'})
        b = self.osm('b.osm', node)
        a = self.osm('a.osm', node)
        found = hubs.read_candidates([b, a])
        self.assertEqual([(c.name, c.region) for c in found], [('Genève', 'a')])

    def test_population_rules(self):
        q = hubs.qualifies_by_population
        self.assertTrue(q(self.candidate('city', 9000)))
        self.assertFalse(q(self.candidate('town', 49999)))
        self.assertTrue(q(self.candidate('town', 50000)))
        self.assertFalse(q(self.candidate('suburb', 149999)))
        self.assertTrue(q(self.candidate('suburb', 150000)))
        self.assertFalse(q(self.candidate('borough', None)))
        self.assertEqual(hubs.radius_km('city'), 10)
        self.assertEqual(hubs.radius_km('borough'), 6)

    def test_wikidata_fallback_uses_cache(self):
        cache = self.dir / 'wikidata.json'
        cache.write_text(json.dumps({'Q1': 88000}))
        calls = []

        def fetch(qids):
            calls.append(list(qids))
            return {'Q2': 61000}

        cached = self.candidate('town', None, 'Q1', osm_id=1)
        fresh = self.candidate('town', None, 'Q2', osm_id=2)
        known = self.candidate('town', 70000, 'Q3', osm_id=3)
        hubs.fill_populations([cached, fresh, known], cache, fetch=fetch)
        self.assertEqual((cached.population, fresh.population, known.population), (88000, 61000, 70000))
        self.assertEqual(calls, [['Q2']])
        self.assertEqual(json.loads(cache.read_text()), {'Q1': 88000, 'Q2': 61000})

    def test_wikidata_failure_raises_and_keeps_cache(self):
        cache = self.dir / 'wikidata.json'
        candidates = [self.candidate('town', None, f'Q{i}', osm_id=i) for i in range(2, 303)]

        def fetch(qids):
            if 'Q2' in qids:
                return {'Q2': 60000}
            raise RuntimeError('Wikidata population lookup failed: HTTP 503')

        with self.assertRaisesRegex(RuntimeError, 'Wikidata'):
            hubs.fill_populations(candidates, cache, fetch=fetch)
        self.assertEqual(json.loads(cache.read_text())['Q2'], 60000)


def hub(name, population, osm_id, region):
    return hubs.Hub(name, 'city', population, 0.0, 0.0, region, 0, osm_id, {}, set(), [], '')


def no_fetch(qids):
    raise AssertionError(f'unexpected Wikidata fetch {qids}')


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.db_path = self.dir / 'climbs.db'
        self.cache = self.dir / 'wikidata.json'
        with closing(create_climbs_db(self.db_path)) as db:
            db.execute('CREATE TABLE climb_places (way_id TEXT PRIMARY KEY, locality TEXT, area TEXT, route TEXT)')
            db.commit()
        self.places = []

    def climbs_near(self, prefix, lat, lon, count, highway='residential'):
        with closing(sqlite3.connect(self.db_path)) as db:
            for i in range(count):
                add(db, f'{prefix}{i}', highway, 500 + i, 8, lat + (i % 10) * 0.001, lon + (i // 10) * 0.001)
            db.commit()

    def place(self, lat, lon, **tags):
        self.places.append((lat, lon, tags))

    def build(self):
        nodes, tags = place_nodes(*self.places)
        osm = write_osm(self.dir / 'region-x.osm', nodes, [], node_tags=tags)
        count = hubs.build_hubs(self.db_path, [osm], self.cache, fetch=no_fetch)
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute('SELECT slug, name, place, population, region, climb_count FROM hubs ORDER BY slug')
            hub_rows = rows.fetchall()
            picks = db.execute(
                'SELECT hub_slug, section, rank, way_id FROM hub_climbs ORDER BY hub_slug, section, rank'
            ).fetchall()
        self.assertEqual(count, len(hub_rows))
        return hub_rows, picks

    def test_slugify(self):
        self.assertEqual(hubs.slugify('Évry-Courcouronnes'), 'evry-courcouronnes')
        self.assertEqual(hubs.slugify("Swain's Lane"), 'swains-lane')
        self.assertEqual(hubs.slugify('St. Albans  (Herts)'), 'st-albans-herts')
        self.assertEqual(hubs.slugify('東京'), '')

    def test_slug_collisions(self):
        found = [
            hub('Richmond', 20000, 2, 'virginia-y'),
            hub('Richmond', 200000, 1, 'london-x'),
            hub('Chuo Ward', 260000, 5, 'kanto'),
            hub('Chuo Ward', 200000, 6, 'kanto'),
            hub('Chuo Ward', 100000, 7, 'kanto'),
        ]
        hubs.assign_slugs(found)
        self.assertEqual(
            [h.slug for h in found],
            ['richmond-virginia-y', 'richmond', 'chuo-ward', 'chuo-ward-kanto', 'chuo-ward-kanto-7'],
        )

    def test_writes_hubs_and_sections(self):
        self.place(51.45, -2.59, place='city', name='Bristol', population='472400')
        self.climbs_near('r', 51.45, -2.59, 20)
        self.climbs_near('t', 51.46, -2.59, 5, highway='path')
        hub_rows, picks = self.build()
        self.assertEqual(hub_rows, [('bristol', 'Bristol', 'city', 472400, 'region-x', 25)])
        self.assertEqual(
            [(s, r) for _, s, r, _ in picks],
            [
                ('road', 1),
                ('road', 2),
                ('road', 3),
                ('road', 4),
                ('road', 5),
                ('trail', 1),
                ('trail', 2),
                ('trail', 3),
                ('trail', 4),
                ('trail', 5),
            ],
        )
        self.assertEqual(picks[0][3], 'r19')

    def test_hub_threshold(self):
        self.place(51.45, -2.59, place='city', name='Bristol')
        self.climbs_near('r', 51.45, -2.59, 19)
        self.assertEqual(self.build(), ([], []))

    def test_small_towns_get_no_hub_however_hilly(self):
        self.place(53.74, -2.01, place='town', name='Hebden Bridge', population='4500')
        self.climbs_near('h', 53.74, -2.01, 300)
        self.assertEqual(self.build(), ([], []))

    def test_writes_overview_facts(self):
        self.place(51.45, -2.59, place='city', name='Bristol')
        self.climbs_near('r', 51.45, -2.59, 20)
        self.climbs_near('t', 51.46, -2.59, 6, highway='path')
        with closing(sqlite3.connect(self.db_path)) as db:
            add(db, 'big', 'tertiary', 1800, 8, 51.47, -2.6)
            db.executemany(
                'INSERT INTO climb_places VALUES (?,?,?,?)',
                [(f'r{i}', 'Totterdown' if i < 12 else 'Clifton', '', '') for i in range(20)]
                + [(f't{i}', 'Clifton', 'Leigh Woods', 'Three Peaks Walk' if i < 2 else '') for i in range(6)]
                + [('big', 'Dundry', 'Lonely Copse', '')],
            )
            db.commit()
        self.build()
        with closing(sqlite3.connect(self.db_path)) as db:
            facts = db.execute(
                'SELECT kind, name, climbs FROM hub_facts WHERE hub_slug = ? ORDER BY kind, rank', ('bristol',)
            ).fetchall()
            biggest = db.execute('SELECT biggest_way_id FROM hubs').fetchone()[0]
        self.assertEqual(
            facts,
            [
                ('area', 'Leigh Woods', 6),
                ('locality', 'Clifton', 14),
                ('locality', 'Totterdown', 12),
                ('locality', 'Dundry', 1),
                ('route', 'Three Peaks Walk', 2),
                ('section', 'road', 21),
                ('section', 'trail', 6),
            ],
        )
        self.assertEqual(biggest, 'big')

    def test_dedupe_drops_smaller_overlapping_hub(self):
        self.place(35.78, 139.60, place='city', name='Asaka', population='140000')
        self.place(35.781, 139.61, place='city', name='Wako', population='83000')
        self.climbs_near('r', 35.78, 139.60, 25)
        hub_rows, _ = self.build()
        self.assertEqual([r[0] for r in hub_rows], ['asaka'])

    def test_same_place_mapped_twice_gets_one_hub(self):
        self.place(43.344, 3.215, place='city', name='Béziers', population='77000')
        self.place(43.345, 3.217, place='town', name='Beziers', population='70000')
        self.climbs_near('near', 43.344, 3.215, 25)
        with closing(sqlite3.connect(self.db_path)) as db:
            for i in range(20):
                add(db, f'far{i}', 'residential', 2000 + i, 9, 43.344 + 8 * KM_LAT, 3.215 + i * 0.0005)
            db.commit()
        hub_rows, _ = self.build()
        self.assertEqual([(r[0], r[2]) for r in hub_rows], [('beziers', 'city')])

    def test_skips_names_without_latin_slug(self):
        self.place(35.68, 139.69, place='city', name='東京')
        self.climbs_near('r', 35.68, 139.69, 25)
        self.assertEqual(self.build(), ([], []))

    def test_requires_climb_places(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute('DROP TABLE climb_places')
        with self.assertRaisesRegex(ValueError, 'climb_places'):
            hubs.build_hubs(self.db_path, [], self.cache, fetch=no_fetch)

    def test_rebuild_is_idempotent(self):
        self.place(51.45, -2.59, place='city', name='Bristol')
        self.climbs_near('r', 51.45, -2.59, 25)
        self.assertEqual(self.build(), self.build())


if __name__ == '__main__':
    unittest.main()
