import itertools
import json
import math
import random
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import patch

import numpy as np

from tests.osm_fixtures import build_climbs_database, chain_ways, extract_ways, write_osm
from tests.test_elevation_sources import response, write_tile
from tests.test_way_chaining import _way as _source_way
from vertfinder_pipeline import process
from vertfinder_pipeline.elevation_sources import make_sampler
from vertfinder_pipeline.models import Way, WayId


def _way(way_id: WayId, pavement: bool = False) -> Way:
    return {'id': way_id, 'highway': 'tertiary', 'name': 'Test Hill', 'nodes': [0, 1, 2], 'pavement': pavement}


NODE_LAT = [51.45, 51.45, 51.46]
NODE_LON = [-2.60, -2.59, -2.58]


class ElevationSourceDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / 'copernicus'
        self.cache.mkdir()
        write_tile(self.cache)
        (self.cache / 'N51W003.hgt').write_bytes(np.full((3601, 3601), 15, dtype='>i2').tobytes())

    def test_invalid_source_is_rejected(self):
        with self.assertRaises(ValueError):
            make_sampler('other', self.cache)
        with self.assertRaises(ValueError):
            process.download_elevation((-3, 51, -2, 52), source='other')

    def test_explicit_copernicus_download_command_writes_only_its_cache(self):
        new_cache = self.root / 'downloaded'
        fixture = next(self.cache.glob('*.tif')).read_bytes()
        with patch('vertfinder_pipeline.elevation_sources.requests.get', return_value=response(fixture)):
            process.download_elevation((-2.9, 51.1, -2.1, 51.9), source='copernicus', cache_dir=new_cache)
        self.assertEqual(len(list(new_cache.glob('*.tif'))), 1)
        np.testing.assert_array_equal(make_sampler('copernicus', new_cache).sample([51.5], [-2.5]), [15])

    def test_default_build_uses_viewfinder_cache(self):
        osm = write_osm(
            self.root / 'input.osm',
            {1: (51.5, -2.5), 2: (51.5, -2.49)},
            [{'id': 1, 'nodes': [1, 2], 'tags': {'highway': 'path'}}],
        )
        with (
            patch('requests.get', side_effect=AssertionError('cached HGT must not use HTTP')),
            redirect_stdout(StringIO()) as log,
        ):
            process.run_process(osm, self.root / 'out', elevation_cache=self.cache)
        self.assertIn('viewfinder', log.getvalue())
        self.assertIn('2 / 2 nodes have valid elevation', log.getvalue())
        self.assertTrue((self.root / 'out' / 'climbs.db').exists())


class ProcessorFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.raster = write_tile(self.cache, values=((0, 30000), (0, 30000)))
        self.osm = write_osm(
            self.root / 'input.osm',
            {1: (51.5, -2.7), 2: (51.5, -2.696), 3: (51.5, -2.692)},
            [{'id': 101, 'nodes': [1, 2, 3], 'tags': {'highway': 'path'}}],
        )

    def run_build(self, output, osm_file=None):
        with (
            redirect_stdout(StringIO()),
            patch('vertfinder_pipeline.elevation_sources.requests.get', side_effect=AssertionError('unexpected HTTP')),
        ):
            process.run_process(osm_file or self.osm, output, elevation_source='copernicus', elevation_cache=self.cache)

    def rows(self, directory):
        with closing(sqlite3.connect(directory / 'climbs.db')) as db:
            return {
                table: db.execute(f'SELECT * FROM {table} ORDER BY 1').fetchall()
                for table in ('climbs', 'way_geometry', 'climbs_rtree')
            }


class ProcessorPathTest(ProcessorFixture):
    def test_tile_output_alias_cannot_overwrite_database(self):
        output = self.root / 'build'
        self.run_build(output)
        database = output / 'climbs.db'
        before = database.read_bytes()
        (output / 'gradients-ways.geojson').symlink_to(database)
        with self.assertRaises(ValueError), redirect_stdout(StringIO()):
            process.run_tiles(output)
        self.assertEqual(database.read_bytes(), before)

    def test_hardlinked_database_cannot_overwrite_osm(self):
        output = self.root / 'build'
        output.mkdir()
        (output / 'climbs.db').hardlink_to(self.osm)
        before = self.osm.read_bytes()
        with self.assertRaises(ValueError):
            self.run_build(output)
        self.assertEqual(self.osm.read_bytes(), before)

    def test_tile_writer_rejects_output_database_collision(self):
        database = self.root / 'climbs.db'
        db = process.open_climbs_db(database)
        db.close()
        before = database.read_bytes()
        with self.assertRaises(ValueError):
            process.build_way_tiles_geojson(database, database)
        self.assertEqual(database.read_bytes(), before)

    def test_separate_output_directories_are_isolated(self):
        first, second = self.root / 'first', self.root / 'second'
        self.run_build(first)
        self.run_build(second)
        self.assertEqual(process.OUT_CLIMBS_DB, Path('climbs.db'))
        self.assertEqual(self.rows(first), self.rows(second))
        self.assertEqual(len(self.rows(first)['climbs']), 1)

    def test_tile_mode_uses_selected_output_directory(self):
        output = self.root / 'build'
        self.run_build(output)
        with redirect_stdout(StringIO()):
            process.run_tiles(output)
        data = json.loads((output / 'gradients-ways.geojson').read_text())
        self.assertEqual(len(data['features']), 1)
        self.assertEqual(str(data['features'][0]['properties']['wayId']), '101')

    def test_source_output_alias_is_rejected_before_source_deletion(self):
        source = self.root / 'climbs.db'
        source.write_bytes(self.osm.read_bytes())
        original = source.read_bytes()
        with self.assertRaises(ValueError):
            self.run_build(self.root, source)
        self.assertEqual(source.read_bytes(), original)

    def test_failed_rebuild_keeps_previous_database(self):
        output = self.root / 'build'
        self.run_build(output)
        before = self.rows(output)
        with (
            patch('vertfinder_pipeline.dataset_metadata.write_metadata', side_effect=RuntimeError('interrupted')),
            self.assertRaisesRegex(RuntimeError, 'interrupted'),
        ):
            self.run_build(output)
        self.assertEqual(self.rows(output), before)
        self.assertEqual(sorted(path.name for path in output.iterdir()), ['climbs.db'])

    def test_bbox_is_west_south_east_north(self):
        output = self.root / 'build'
        with redirect_stdout(StringIO()):
            process.run_process(
                self.osm,
                output,
                elevation_source='copernicus',
                elevation_cache=self.cache,
                bbox=(-2.75, 51.45, -2.65, 51.55),
            )
        self.assertEqual(len(self.rows(output)['climbs']), 1)
        with redirect_stdout(StringIO()):
            process.run_process(
                self.osm,
                output,
                elevation_source='copernicus',
                elevation_cache=self.cache,
                bbox=(51.45, -2.75, 51.55, -2.65),
            )
        self.assertEqual(self.rows(output)['climbs'], [])

    def test_missing_explicit_input_does_not_create_outputs(self):
        output = self.root / 'missing'
        with self.assertRaises(ValueError):
            self.run_build(output, self.root / 'absent.osm')
        self.assertFalse(output.exists())


class ProcessorBuildTest(ProcessorFixture):
    def test_nonqualifying_and_disconnected_ways(self):
        write_osm(
            self.osm,
            {
                1: (51.5, -2.7),
                2: (51.5, -2.696),
                3: (51.6, -2.7),
                4: (51.6, -2.696),
                5: (51.55, -2.7),
                6: (51.55, -2.6999),
            },
            [
                {'id': 101, 'nodes': [1, 2], 'tags': {'highway': 'path'}},
                {'id': 102, 'nodes': [3, 4], 'tags': {'highway': 'path'}},
                {'id': 103, 'nodes': [5, 6], 'tags': {'highway': 'path'}},
            ],
        )
        self.run_build(self.root / 'build')
        self.assertEqual(len(self.rows(self.root / 'build')['climbs']), 2)

    def test_zero_qualifying_hills_emits_valid_empty_database(self):
        self.raster.unlink()
        write_tile(self.cache, values=((0, 0), (0, 0)))
        self.run_build(self.root / 'flat')
        self.assertEqual(self.rows(self.root / 'flat')['climbs'], [])


class WayGeometryTest(unittest.TestCase):
    def setUp(self):
        self.db = process.open_climbs_db(Path(tempfile.mkdtemp()) / 'climbs.db')

    def tearDown(self):
        self.db.close()

    def _write(self, w):
        features = [
            process._make_feature([[-2.60, 51.45], [-2.59, 51.45]], 5.0, w),
            process._make_feature([[-2.59, 51.45], [-2.58, 51.46]], -2.5, w),
        ]
        process.annotate_way_stats(features)
        process.write_climb_row(self.db, features, w, NODE_LAT, NODE_LON)

    def test_writes_segments_in_way_order(self):
        self._write(_way('123_4'))
        (geometry,) = self.db.execute('SELECT geometry FROM way_geometry WHERE way_id = ?', ('123_4',)).fetchone()
        self.assertEqual(
            json.loads(geometry),
            [
                {'coords': [[-2.60, 51.45], [-2.59, 51.45]], 'gradient': 5.0},
                {'coords': [[-2.59, 51.45], [-2.58, 51.46]], 'gradient': -2.5},
            ],
        )

    def test_numeric_way_id_joins_to_climbs_row(self):
        self._write(_way(987654))
        rows = self.db.execute(
            'SELECT c.way_id FROM climbs c JOIN way_geometry g ON g.way_id = c.way_id WHERE c.way_id = ?',
            ('987654',),
        ).fetchall()
        self.assertEqual(rows, [('987654',)])

    def test_indexes_midpoint_in_rtree(self):
        self._write(_way('123_4'))
        query = """
            SELECT c.way_id FROM climbs_rtree r JOIN climbs c ON c.rowid = r.id
             WHERE r.max_lat >= ? AND r.min_lat <= ? AND r.max_lon >= ? AND r.min_lon <= ?"""
        self.assertEqual(self.db.execute(query, (51.44, 51.46, -2.60, -2.58)).fetchall(), [('123_4',)])
        self.assertEqual(self.db.execute(query, (55.0, 56.0, -4.0, -3.0)).fetchall(), [])

    def test_stores_gap_dist(self):
        self._write(_way('1'))
        (gap_dist,) = self.db.execute("SELECT gap_dist_m FROM climbs WHERE way_id = '1'").fetchone()
        self.assertIsInstance(gap_dist, float)
        self.assertGreater(gap_dist, 0)

    def test_stores_pavement_flag(self):
        self._write(_way('1', pavement=True))
        self._write(_way('2', pavement=False))
        rows = self.db.execute('SELECT way_id, pavement FROM climbs ORDER BY way_id').fetchall()
        self.assertEqual(rows, [('1', 1), ('2', 0)])

    def test_stores_steps_flag_when_any_source_part_is_steps(self):
        stepped = {
            **_way('1'),
            'highway': 'path',
            'source_parts': [{'tags': {'highway': 'path'}}, {'tags': {'highway': 'steps'}}],
        }
        unstepped = {**_way('2'), 'highway': 'path', 'source_parts': [{'tags': {'highway': 'path'}}]}
        self._write(stepped)
        self._write(unstepped)
        self._write({**_way('3'), 'highway': 'steps'})
        rows = self.db.execute('SELECT way_id, has_steps FROM climbs ORDER BY way_id').fetchall()
        self.assertEqual(rows, [('1', 1), ('2', 0), ('3', 1)])


SEG_A = {'coords': [[-2.60, 51.45], [-2.59, 51.45]], 'gradient': 6.0}
SEG_B = {'coords': [[-2.59, 51.45], [-2.58, 51.46]], 'gradient': 7.0}
SEG_C = {'coords': [[-2.50, 51.40], [-2.49, 51.41]], 'gradient': 8.0}


class WayTileFeaturesTest(unittest.TestCase):
    def _features(
        self, segments, way_id='123', dist_m=800.0, avg_grad=6.5, pavement=False, gap_dist_m=1000.0, steps=False
    ):
        return process.way_tile_features(way_id, 'tertiary', dist_m, avg_grad, pavement, steps, segments, gap_dist_m)

    def test_touching_segments_join_into_one_line(self):
        (feature,) = self._features([SEG_A, SEG_B])
        self.assertEqual(
            feature['geometry'],
            {
                'type': 'LineString',
                'coordinates': [[-2.60, 51.45], [-2.59, 51.45], [-2.58, 51.46]],
            },
        )

    def test_non_touching_segments_become_separate_lines_with_same_properties(self):
        features = self._features([SEG_A, SEG_B, SEG_C])
        self.assertEqual(
            [f['geometry']['coordinates'] for f in features],
            [
                [[-2.60, 51.45], [-2.59, 51.45], [-2.58, 51.46]],
                [[-2.50, 51.40], [-2.49, 51.41]],
            ],
        )
        self.assertEqual([f['geometry']['type'] for f in features], ['LineString', 'LineString'])
        self.assertEqual(features[0]['properties'], features[1]['properties'])

    def test_properties_are_exactly_the_per_way_fields(self):
        (feature,) = self._features([SEG_A])
        self.assertEqual(
            feature['properties'],
            {
                'wayId': 123,
                'highway': 'tertiary',
                'wayDist': 800.0,
                'wayAvgGrad': 6.5,
                'wayGapDist': 1000.0,
                'colorAvg': process.gradient_color(6.5),
                'pavement': False,
                'steps': False,
            },
        )

    def test_pavement_flag_is_a_property(self):
        (feature,) = self._features([SEG_A], pavement=True)
        self.assertIs(feature['properties']['pavement'], True)

    def test_steps_flag_is_a_property(self):
        (feature,) = self._features([SEG_A], steps=1)
        self.assertIs(feature['properties']['steps'], True)

    def test_numeric_way_id_becomes_int(self):
        (feature,) = self._features([SEG_A], way_id='3552330')
        self.assertEqual(feature['properties']['wayId'], 3552330)

    def test_split_way_id_stays_string(self):
        (feature,) = self._features([SEG_A], way_id='123_1')
        self.assertEqual(feature['properties']['wayId'], '123_1')

    def test_way_at_thresholds_has_no_zoom_limit(self):
        (feature,) = self._features([SEG_A], dist_m=500.0, avg_grad=5.0)
        self.assertNotIn('tippecanoe', feature)

    def test_short_way_only_from_detail_zoom(self):
        (feature,) = self._features([SEG_A], dist_m=499.9, avg_grad=9.0)
        self.assertEqual(feature['tippecanoe'], {'minzoom': 14})

    def test_gentle_way_only_from_detail_zoom(self):
        (feature,) = self._features([SEG_A], dist_m=2000.0, avg_grad=4.9)
        self.assertEqual(feature['tippecanoe'], {'minzoom': 14})

    def test_zoom_limit_applies_to_every_line_of_a_way(self):
        features = self._features([SEG_A, SEG_C], dist_m=300.0)
        self.assertEqual([f['tippecanoe'] for f in features], [{'minzoom': 14}, {'minzoom': 14}])


class RawWayFeaturesTest(unittest.TestCase):
    def test_zero_length_segments_preserve_neighboring_gradients(self):
        for longitudes, elevations, expected_count in (
            ([0.0, 0.0, 0.001], [0.0, 0.0, 10.0], 1),
            ([0.0, 0.001, 0.001], [0.0, 10.0, 10.0], 1),
            ([0.0, 0.001, 0.001, 0.002], [0.0, 10.0, 10.0, 20.0], 2),
        ):
            with self.subTest(longitudes=longitudes):
                way: Way = {**_way(1), 'nodes': list(range(len(longitudes)))}
                features = process.way_features(way, [0.0] * len(longitudes), longitudes, elevations)
                self.assertEqual(len(features), expected_count)
                self.assertEqual([feature['properties']['gradient'] for feature in features], [9.0] * expected_count)
                self.assertEqual(features[0]['geometry']['coordinates'][0], [0.0, 0.0])
                self.assertEqual(features[-1]['geometry']['coordinates'][-1], [longitudes[-1], 0.0])

    def test_way_with_only_zero_length_segments_has_no_features(self):
        features = process.way_features(_way(1), [0.0] * 3, [0.0] * 3, [10.0] * 3)
        self.assertEqual(features, [])


class BucketedAvgGradTest(unittest.TestCase):
    def test_noise_within_a_bucket_cancels(self):
        self.assertAlmostEqual(process.bucketed_avg_grad([(10.0, 50.0), (-10.0, 50.0)]), 0.0)

    def test_steady_climb_keeps_its_gradient(self):
        self.assertAlmostEqual(process.bucketed_avg_grad([(6.0, 60.0), (6.0, 60.0), (6.0, 60.0)]), 6.0)

    def test_buckets_are_weighted_by_length_including_the_trailing_partial_bucket(self):
        # buckets: [4@100], [10@50] -> (400 + 500) / 150
        self.assertAlmostEqual(process.bucketed_avg_grad([(4.0, 100.0), (10.0, 50.0)]), 6.0)

    def test_buckets_start_from_the_downhill_end(self):
        # net descent, so bucket from the end: [-9@60, 2@60] -> 3.5 over 120, [2@60] -> 2 over 60
        self.assertAlmostEqual(process.bucketed_avg_grad([(2.0, 60.0), (2.0, 60.0), (-9.0, 60.0)]), 3.0)

    def test_zero_length_way(self):
        self.assertEqual(process.bucketed_avg_grad([]), 0.0)


class AnnotateWayStatsTest(unittest.TestCase):
    def test_way_avg_grad_uses_100m_buckets_not_raw_segments(self):
        w = _way(1)
        features = [
            process._make_feature([[-2.6000, 51.45], [-2.6004, 51.45]], 10.0, w),
            process._make_feature([[-2.6004, 51.45], [-2.6008, 51.45]], -10.0, w),
        ]
        process.annotate_way_stats(features)
        self.assertEqual(features[0]['properties']['wayAvgGrad'], 0.0)

    def test_way_gap_dist_weights_segments_by_gap_factor(self):
        w = _way(1)
        step = 100 / 111195
        features = [
            process._make_feature([[-2.6, 51.45], [-2.6, 51.45 + step]], 10.0, w),
            process._make_feature([[-2.6, 51.45 + step], [-2.6, 51.45 + 2 * step]], 0.0, w),
        ]
        process.annotate_way_stats(features)
        dists = [process.segment_dist(f['geometry']['coordinates']) for f in features]
        for f in features:
            self.assertEqual(f['properties']['wayGapDist'], round(1.46 * dists[0] + dists[1], 1))
        self.assertAlmostEqual(features[0]['properties']['wayGapDist'], 246.0, delta=0.5)


class BuildWayTilesGeojsonTest(unittest.TestCase):
    def test_short_climbs_enter_the_overview_only_in_sparse_areas(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with closing(process.open_climbs_db(path / 'climbs.db')) as db:
                # The dense climbs straddle a zoom-13 tile boundary.
                midpoint_groups = [
                    ('sparse', 40, 52.20, 0.1),
                    ('dense-west', 20, 51.45, -2.61),
                    ('dense-east', 21, 51.45, -2.58),
                ]
                for prefix, count, lat, lon in midpoint_groups:
                    for i in range(count):
                        geometry = json.dumps([{'coords': [[lon, lat], [lon + 0.002, lat + 0.002]], 'gradient': 6}])
                        way_id = f'{prefix}-{i}'
                        db.execute(
                            'INSERT INTO climbs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                            (way_id, '', 'footway', 300, 6, 0, lat, lon, 300, 0),
                        )
                        db.execute('INSERT INTO way_geometry VALUES (?, ?)', (way_id, geometry))
                db.commit()
            process.build_way_tiles_geojson(path / 'climbs.db', path / 'ways.geojson')
            features = json.loads((path / 'ways.geojson').read_text())['features']
            sparse = [f for f in features if f['properties']['wayId'].startswith('sparse-')]
            dense = [f for f in features if f['properties']['wayId'].startswith('dense-')]
            self.assertEqual((len(sparse), len(dense)), (40, 41))
            self.assertTrue(all(f['properties']['sparse'] is True for f in sparse))
            self.assertTrue(all('tippecanoe' not in f for f in sparse))
            self.assertTrue(all('sparse' not in f['properties'] for f in dense))
            self.assertTrue(all(f['tippecanoe'] == {'minzoom': 14} for f in dense))

    def test_writes_one_feature_per_way_from_climbs_db(self):
        tmp = Path(tempfile.mkdtemp())
        db = process.open_climbs_db(tmp / 'climbs.db')
        for way_id in (987654, '123_4'):
            w = _way(way_id, pavement=way_id == 987654)
            if way_id == '123_4':
                w['highway'] = 'steps'
            features = [
                process._make_feature([[-2.60, 51.45], [-2.59, 51.45]], 5.0, w),
                process._make_feature([[-2.59, 51.45], [-2.58, 51.46]], -2.5, w),
            ]
            process.annotate_way_stats(features)
            process.write_climb_row(db, features, w, NODE_LAT, NODE_LON)
        db.commit()
        db.close()

        count = process.build_way_tiles_geojson(tmp / 'climbs.db', tmp / 'ways.geojson')

        collection = json.loads((tmp / 'ways.geojson').read_text())
        self.assertEqual(count, 2)
        self.assertEqual(collection['type'], 'FeatureCollection')
        self.assertEqual(
            sorted(
                f['properties']['wayId'] for f in collection['features'] if isinstance(f['properties']['wayId'], int)
            ),
            [987654],
        )
        self.assertEqual(
            [f['properties']['wayId'] for f in collection['features'] if isinstance(f['properties']['wayId'], str)],
            ['123_4'],
        )
        for f in collection['features']:
            self.assertEqual(f['geometry']['coordinates'], [[-2.60, 51.45], [-2.59, 51.45], [-2.58, 51.46]])
            self.assertIs(f['properties']['pavement'], f['properties']['wayId'] == 987654)
            self.assertIs(f['properties']['steps'], f['properties']['wayId'] == '123_4')
            self.assertGreater(f['properties']['wayGapDist'], f['properties']['wayDist'])


class ShortStaircaseTest(unittest.TestCase):
    LATITUDES: ClassVar[list[float]] = [51.44, 51.440195, 51.44039, 51.440585]
    LONGITUDES: ClassVar[list[float]] = [-2.58] * 4
    ELEVATIONS: ClassVar[list[float]] = [0.0, 10.0, 20.0, 30.0]

    def way(self, highway):
        return {
            'id': 7,
            'name': '',
            'highway': highway,
            'nodes': [0, 1, 2, 3],
            'pavement': False,
            'source_parts': [{'tags': {'highway': highway}}],
        }

    def test_staircase_qualifies_by_height_gained_instead_of_length(self):
        self.assertTrue(process.meets_climb_minimum(65, 40, steps_only=True))
        self.assertFalse(process.meets_climb_minimum(65, 20, steps_only=True))
        self.assertFalse(process.meets_climb_minimum(65, 40))

    def test_staircase_shares_the_gradient_minimum(self):
        self.assertFalse(process.meets_climb_minimum(1000, 4, steps_only=True))

    def test_staircase_steeper_than_45_degrees_on_average_is_implausible(self):
        self.assertTrue(process.meets_climb_minimum(30, 100, steps_only=True))
        self.assertFalse(process.meets_climb_minimum(7.1, 6982.2, steps_only=True))
        self.assertFalse(process.meets_climb_minimum(38.6, 142.7, steps_only=True))

    def written_ids(self, ways, elevations=None):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'climbs.db'
            with redirect_stdout(StringIO()):
                build_climbs_database(ways, self.LATITUDES, self.LONGITUDES, elevations or self.ELEVATIONS, path)
            with closing(sqlite3.connect(path)) as db:
                return [row[0] for row in db.execute('SELECT way_id FROM climbs')]

    def test_short_staircase_in_a_tunnel_is_not_written(self):
        tunnel = {**self.way('steps'), 'source_parts': [{'tags': {'highway': 'steps', 'tunnel': 'yes'}}]}
        self.assertEqual(self.written_ids([tunnel]), [])

    def test_staircase_marked_tunnel_no_or_building_passage_still_qualifies(self):
        for tunnel in ('no', 'building_passage'):
            with self.subTest(tunnel=tunnel):
                staircase = {**self.way('steps'), 'source_parts': [{'tags': {'highway': 'steps', 'tunnel': tunnel}}]}
                self.assertEqual(self.written_ids([staircase]), ['7'])

    def test_short_staircase_with_a_missing_elevation_is_not_written(self):
        self.assertEqual(self.written_ids([self.way('steps')], [0.0, 10.0, math.nan, 30.0]), [])

    def test_short_staircase_on_an_elevation_void_is_not_written(self):
        self.assertEqual(self.written_ids([self.way('steps')], [-1734.1, -1700.0, -1680.0, -1650.0]), [])

    def test_all_steps_needs_every_source_part_to_be_steps(self):
        self.assertTrue(process.all_steps(self.way('steps')))
        mixed = cast(
            Any, {**self.way('steps'), 'source_parts': [{'tags': {'highway': 'steps'}}, {'tags': {'highway': 'path'}}]}
        )
        self.assertFalse(process.all_steps(mixed))
        self.assertFalse(process.all_steps(self.way('path')))

    def test_short_staircase_is_kept_whole_by_core_trimming(self):
        (way,) = process.trim_ways_to_climb_cores(
            [self.way('steps')], self.LATITUDES, self.LONGITUDES, self.ELEVATIONS, quiet=True
        )
        self.assertTrue(way.get('climb', True))

    def test_short_staircase_is_written_but_short_path_is_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'climbs.db'
            ways = [self.way('steps'), {**self.way('path'), 'id': 8}]
            with redirect_stdout(StringIO()):
                build_climbs_database(ways, self.LATITUDES, self.LONGITUDES, self.ELEVATIONS, path)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT way_id, has_steps FROM climbs').fetchall(), [('7', 1)])


if __name__ == '__main__':
    unittest.main()


class IsRunnableWayTest(unittest.TestCase):
    def test_excludes_explicit_t3_to_t6(self):
        for scale in (
            'demanding_mountain_hiking',
            'alpine_hiking',
            'demanding_alpine_hiking',
            'difficult_alpine_hiking',
        ):
            with self.subTest(scale=scale):
                self.assertFalse(process.is_runnable_way({'highway': 'path', 'sac_scale': scale}))

    def test_keeps_allowed_and_unknown_sac_values(self):
        for scale in ('strolling', 'hiking', 'mountain_hiking', None, 'unknown'):
            with self.subTest(scale=scale):
                self.assertTrue(process.is_runnable_way({'highway': 'path', 'sac_scale': scale}))
                self.assertFalse(process.is_runnable_way({'highway': 'path', 'sac_scale': scale, 'foot': 'no'}))

    def test_technical_exclusion_wins_over_foot_permission(self):
        self.assertFalse(
            process.is_runnable_way(
                {'highway': 'path', 'sac_scale': 'demanding_mountain_hiking', 'foot': 'yes', 'access': 'private'}
            )
        )

    def test_public_road_is_runnable(self):
        self.assertTrue(process.is_runnable_way({'highway': 'residential'}))

    def test_private_access_is_excluded(self):
        self.assertFalse(process.is_runnable_way({'highway': 'residential', 'access': 'private'}))

    def test_private_access_with_foot_permission_is_runnable(self):
        for foot in ('yes', 'designated', 'permissive'):
            self.assertTrue(process.is_runnable_way({'highway': 'track', 'access': 'private', 'foot': foot}))

    def test_foot_prohibited_is_excluded(self):
        for foot in ('no', 'private'):
            self.assertFalse(process.is_runnable_way({'highway': 'cycleway', 'foot': foot}))

    def test_car_park_and_driveway_services_are_excluded(self):
        for service in ('parking_aisle', 'driveway', 'drive-through'):
            self.assertFalse(process.is_runnable_way({'highway': 'service', 'service': service}))

    def test_crossings_and_islands_are_excluded(self):
        for footway in ('crossing', 'traffic_island', 'link', 'access_aisle'):
            self.assertFalse(process.is_runnable_way({'highway': 'footway', 'footway': footway}))

    def test_separately_mapped_pavements_are_runnable(self):
        self.assertTrue(process.is_runnable_way({'highway': 'footway', 'footway': 'sidewalk'}))

    def test_indoor_and_area_ways_are_excluded(self):
        self.assertFalse(process.is_runnable_way({'highway': 'footway', 'indoor': 'yes'}))
        self.assertFalse(process.is_runnable_way({'highway': 'footway', 'area': 'yes'}))


class MeetsClimbMinimumTest(unittest.TestCase):
    def test_climb_at_minimum_is_kept(self):
        self.assertTrue(process.meets_climb_minimum(200.0, 5.0))

    def test_short_climb_is_dropped(self):
        self.assertFalse(process.meets_climb_minimum(199.9, 8.0))

    def test_shallow_climb_is_dropped(self):
        self.assertFalse(process.meets_climb_minimum(1000.0, 4.99))


class SourceExtractionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'fixture.osm'

    def extract(self, nodes, ways, bbox=None):
        write_osm(self.path, nodes, ways)
        return extract_ways(self.path, bbox=bbox)

    def test_real_osm_preserves_large_ids_and_distinct_same_coordinate_nodes(self):
        ways, lat, lon = self.extract(
            {9000000002: (51, -2), 9000000003: (51, -1.999), 9000000004: (51, -1.999), 9000000005: (51, -1.998)},
            [
                {
                    'id': 9000000001,
                    'nodes': [9000000002, 9000000003],
                    'tags': {
                        'highway': 'path',
                        'name': 'Oak',
                        'surface': 'gravel',
                        'bridge': 'yes',
                        'foot:conditional': 'yes @ daylight',
                        'fixme': 'unrelated',
                    },
                },
                {
                    'id': 9000000009,
                    'nodes': [9000000004, 9000000005],
                    'tags': {'highway': 'cycleway', 'surface': 'asphalt'},
                },
                {'id': 9000000011, 'nodes': [9000000003, 9000000004], 'tags': {'highway': 'steps'}},
                {
                    'id': 9000000012,
                    'nodes': [9000000004, 9000000005],
                    'tags': {'highway': 'path', 'sac_scale': 'alpine_hiking'},
                },
            ],
        )
        self.assertEqual(len(ways), 3)
        self.assertEqual(len(lat), 4)
        self.assertNotEqual(ways[0]['nodes'][-1], ways[1]['nodes'][0])
        self.assertEqual(lon[ways[0]['nodes'][-1]], lon[ways[1]['nodes'][0]])
        self.assertEqual(
            ways[0]['source_parts'],
            [
                {
                    'way_id': 9000000001,
                    'start': 0,
                    'end': 1,
                    'source_start': 0,
                    'source_end': 1,
                    'reversed': False,
                    'pavement': False,
                    'tags': {
                        'highway': 'path',
                        'name': 'Oak',
                        'surface': 'gravel',
                        'bridge': 'yes',
                        'foot:conditional': 'yes @ daylight',
                    },
                }
            ],
        )
        self.assertEqual(ways[1]['source_parts'][0]['tags']['surface'], 'asphalt')
        self.assertEqual(ways[2]['highway'], 'steps')

    def test_separately_mapped_pavement_is_a_road_with_a_pavement(self):
        ways, _, _ = self.extract(
            {1: (51, -2), 2: (51, -1.999), 3: (51, -1.998)},
            [
                {'id': 10, 'nodes': [1, 2], 'tags': {'highway': 'footway', 'footway': 'sidewalk'}},
                {'id': 11, 'nodes': [2, 3], 'tags': {'highway': 'footway'}},
            ],
        )
        self.assertEqual([(w['highway'], w['pavement']) for w in ways], [('sidewalk', True), ('footway', False)])
        self.assertEqual(ways[0]['source_parts'][0]['tags']['highway'], 'sidewalk')

    def test_steps_retain_access_indoor_and_difficulty_exclusions(self):
        ways, _, _ = self.extract(
            {1: (50.2, -5.5), 2: (50.201, -5.5)},
            [
                {'id': index, 'nodes': [1, 2], 'tags': {'highway': 'steps', **tags}}
                for index, tags in enumerate(
                    (
                        {},
                        {'foot': 'no'},
                        {'access': 'private'},
                        {'indoor': 'yes'},
                        {'area': 'yes'},
                        {'sac_scale': 'alpine_hiking'},
                    ),
                    1,
                )
            ],
        )
        self.assertEqual([way['id'] for way in ways], [1])

    def test_bbox_drop_does_not_claim_artificial_edge_as_source(self):
        ways, _, _ = self.extract(
            {1: (0, 0), 2: (5, 5), 3: (0, 0.001), 4: (0, 0.002)},
            [{'id': 7, 'nodes': [1, 2, 3, 4], 'tags': {'highway': 'path'}}],
            bbox=(-1, -1, 1, 1),
        )
        self.assertEqual(list(ways[0]['nodes']), [0, 1, 2])
        parts = ways[0]['source_parts']
        self.assertEqual(
            [(part['start'], part['end'], part['source_start'], part['source_end']) for part in parts], [(1, 2, 2, 3)]
        )

    def test_missing_node_reference_records_gap_without_changing_parser_policy(self):
        ways, _, _ = self.extract(
            {1: (51, -2), 3: (51, -1.999), 4: (51, -1.998)},
            [{'id': 7, 'nodes': [1, 99, 3, 4], 'tags': {'highway': 'path'}}],
        )
        self.assertEqual(
            [
                (part['start'], part['end'], part['source_start'], part['source_end'])
                for part in ways[0]['source_parts']
            ],
            [(1, 2, 2, 3)],
        )

    def test_invalid_osm_preserves_parse_failure(self):
        self.path.write_text('<osm version="0.6"><way')
        with self.assertRaises(RuntimeError):
            extract_ways(self.path)


class HighwayOfTest(unittest.TestCase):
    def test_separately_mapped_pavement_gets_its_own_highway(self):
        self.assertEqual(process.highway_of({'highway': 'footway', 'footway': 'sidewalk'}), 'sidewalk')

    def test_other_ways_keep_their_highway(self):
        for tags in (
            {'highway': 'footway'},
            {'highway': 'footway', 'footway': 'path'},
            {'highway': 'residential', 'footway': 'sidewalk'},
        ):
            self.assertEqual(process.highway_of(tags), tags['highway'])


class HasPavementTest(unittest.TestCase):
    def test_pavement_on_either_or_both_sides(self):
        for tags in (
            {'sidewalk': 'both'},
            {'sidewalk': 'left'},
            {'sidewalk': 'right'},
            {'sidewalk': 'yes'},
            {'sidewalk': 'separate'},
            {'sidewalk:both': 'yes'},
            {'sidewalk:left': 'yes', 'sidewalk:right': 'no'},
            {'sidewalk:right': 'separate'},
        ):
            self.assertTrue(process.has_pavement(tags), tags)

    def test_separately_mapped_pavement_is_a_pavement(self):
        self.assertTrue(process.has_pavement({'highway': 'footway', 'footway': 'sidewalk'}))

    def test_no_pavement_or_untagged(self):
        for tags in (
            {},
            {'sidewalk': 'no'},
            {'sidewalk': 'none'},
            {'sidewalk:both': 'no'},
            {'sidewalk:left': 'no', 'sidewalk:right': 'no'},
        ):
            self.assertFalse(process.has_pavement(tags), tags)


def _chain_way(way_id, nodes, pavement, name='Test Hill'):
    return {'id': way_id, 'name': name, 'highway': 'residential', 'nodes': nodes, 'pavement': pavement}


class MergeConnectedWaysPavementTest(unittest.TestCase):
    def test_chain_has_pavement_only_if_every_way_does(self):
        (merged,) = chain_ways(
            [
                _chain_way(1, [0, 1], True),
                _chain_way(2, [1, 2], True),
                _chain_way(3, [2, 3], True),
            ]
        )
        self.assertTrue(merged['pavement'])

    def test_one_way_without_pavement_clears_the_chain(self):
        for missing in (0, 1, 2):
            ways = [_chain_way(i, [i, i + 1], i != missing) for i in range(3)]
            (merged,) = chain_ways(ways)
            self.assertFalse(merged['pavement'], missing)

    def test_unnamed_chain_combines_pavement(self):
        (merged,) = chain_ways(
            [
                _chain_way(1, [0, 1], True, name=''),
                _chain_way(2, [1, 2], False, name=''),
            ]
        )
        self.assertFalse(merged['pavement'])

    def test_single_way_keeps_its_flag(self):
        (merged,) = chain_ways([_chain_way(1, [0, 1], True)])
        self.assertTrue(merged['pavement'])


class SplitWaysPavementTest(unittest.TestCase):
    def test_sub_ways_inherit_pavement(self):
        w = _chain_way(1, list(range(5)), True)
        subs = process.split_ways_at_direction_changes([w], [0, 10, 20, 10, 0], min_prominence_m=5.0)
        self.assertGreater(len(subs), 1)
        self.assertTrue(all(s['pavement'] for s in subs))


class JoiningIntegrationTest(unittest.TestCase):
    def parse(self, nodes, ways, bbox=None):
        with tempfile.TemporaryDirectory() as temporary:
            path = write_osm(Path(temporary) / 'fixture.osm', nodes, ways)
            return extract_ways(path, bbox=bbox)

    def test_short_paths_and_steps_form_one_qualifying_coastal_climb(self):
        ways, latitudes, longitudes = self.parse(
            {1: (0, 0), 2: (0, 0.0009), 3: (0, 0.00117), 4: (0, 0.00207)},
            [
                {'id': 101, 'nodes': [1, 2], 'tags': {'highway': 'path'}},
                {'id': 100, 'nodes': [2, 3], 'tags': {'highway': 'steps'}},
                {'id': 103, 'nodes': [3, 4], 'tags': {'highway': 'footway'}},
            ],
        )
        self.assertEqual(len(ways), 3)
        merged = chain_ways(ways)
        self.assertEqual(len(merged), 1)
        self.assertEqual({part['way_id'] for part in merged[0]['source_parts']}, {100, 101, 103})
        features = process.way_features(merged[0], latitudes, longitudes, [0, 8, 11, 19])
        process.annotate_way_stats(features)
        properties = features[0]['properties']
        self.assertAlmostEqual(properties['wayDist'], 230.2, places=1)
        self.assertTrue(process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']))
        with tempfile.TemporaryDirectory() as temporary:
            db = process.open_climbs_db(Path(temporary) / 'climbs.db')
            try:
                process.write_climb_row(db, features, merged[0], latitudes, longitudes)
                self.assertEqual(
                    db.execute('SELECT way_id, highway, has_steps FROM climbs').fetchall(), [('100', 'steps', 1)]
                )
            finally:
                db.close()

    def test_short_named_pieces_form_one_qualifying_500m_climb(self):
        ways, latitudes, longitudes = self.parse(
            {1: (0, 0), 2: (0, 0.00135), 3: (0, 0.00297), 4: (0, 0.0045)},
            [
                {'id': 101, 'nodes': [1, 2], 'tags': {'highway': 'path', 'name': 'Oak'}},
                {'id': 102, 'nodes': [2, 3], 'tags': {'highway': 'path', 'name': 'Maple'}},
                {'id': 103, 'nodes': [3, 4], 'tags': {'highway': 'path'}},
            ],
        )
        elevations = [0, 12, 26.4, 40]
        for way in ways:
            features = process.way_features(way, latitudes, longitudes, elevations)
            process.annotate_way_stats(features)
            properties = features[0]['properties']
            self.assertFalse(process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']))
        merged = chain_ways(ways)
        self.assertEqual(len(merged), 1)
        self.assertEqual([part['way_id'] for part in merged[0]['source_parts']], [101, 102, 103])
        features = process.way_features(merged[0], latitudes, longitudes, elevations)
        process.annotate_way_stats(features)
        properties = features[0]['properties']
        self.assertAlmostEqual(properties['wayDist'], 500.4, places=1)
        self.assertEqual(properties['wayAvgGrad'], 8)
        self.assertTrue(process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']))
        with tempfile.TemporaryDirectory() as temporary:
            db = process.open_climbs_db(Path(temporary) / 'climbs.db')
            try:
                process.write_climb_row(db, features, merged[0], latitudes, longitudes)
                self.assertEqual(db.execute('SELECT way_id, avg_grad FROM climbs').fetchall(), [('101', 8.0)])
                stored = json.loads(db.execute('SELECT geometry FROM way_geometry').fetchone()[0])
                self.assertEqual(
                    process._way_lines(stored), [[[0.0, 0.0], [0.00135, 0.0], [0.00297, 0.0], [0.0045, 0.0]]]
                )
            finally:
                db.close()

    def test_same_source_retracing_cannot_manufacture_200m_climb(self):
        ways = chain_ways([_source_way(1, [0, 1, 2, 1, 3], name='Oak'), _source_way(2, [3, 4], name='Birch')])
        latitudes = [0, 0, 0, 0.00036, 0.00072]
        longitudes = [0, 0.00036, 0.00072, 0.00036, 0.00036]
        elevations = [0, 4, 8, 8, 12]
        accepted = []
        for way in process.split_ways_at_direction_changes(ways, elevations):
            edges = [(min(a, b), max(a, b)) for a, b in itertools.pairwise(way['nodes']) if a != b]
            self.assertEqual(len(edges), len(set(edges)))
            features = process.way_features(way, latitudes, longitudes, elevations)
            process.annotate_way_stats(features)
            properties = features[0]['properties']
            if process.meets_climb_minimum(properties['wayDist'], properties['wayAvgGrad']):
                accepted.append(properties)
        self.assertEqual(accepted, [])
        self.assertEqual(sum(len(way['nodes']) - 1 for way in ways), 5)

    def test_excluded_connectors_are_not_bridged(self):
        for connector in ({'highway': 'steps', 'foot': 'no'}, {'highway': 'path', 'sac_scale': 'alpine_hiking'}):
            with self.subTest(connector=connector):
                ways, _, _ = self.parse(
                    {i: (51, -2 + i * 0.001) for i in (1, 2, 3, 4)},
                    [
                        {'id': 1, 'nodes': [1, 2], 'tags': {'highway': 'path', 'name': 'Hill'}},
                        {'id': 2, 'nodes': [2, 3], 'tags': connector},
                        {'id': 3, 'nodes': [3, 4], 'tags': {'highway': 'path', 'name': 'Hill'}},
                    ],
                )
                merged = chain_ways(ways)
                self.assertEqual(len(merged), 2)
                self.assertEqual([len(way['nodes']) for way in merged], [2, 2])

    def test_road_trail_boundary_stops_in_real_extraction(self):
        ways, _, _ = self.parse(
            {i: (51, -2 + i * 0.001) for i in (1, 2, 3)},
            [
                {'id': 1, 'nodes': [1, 2], 'tags': {'highway': 'path', 'name': 'Hill'}},
                {'id': 2, 'nodes': [2, 3], 'tags': {'highway': 'residential', 'name': 'Hill'}},
            ],
        )
        self.assertEqual(len(chain_ways(ways)), 2)

    def test_bbox_artificial_edge_is_removed_before_gradients(self):
        ways, _, _ = self.parse(
            {1: (0, 0), 2: (5, 5), 3: (0, 0.001), 4: (0, 0.002)},
            [{'id': 7, 'nodes': [1, 2, 3, 4], 'tags': {'highway': 'path'}}],
            bbox=(-1, -1, 1, 1),
        )
        (merged,) = chain_ways(ways)
        self.assertEqual(list(merged['nodes']), [1, 2])
        self.assertEqual(merged['source_parts'][0]['source_start'], 2)

    def test_direction_split_retains_shared_node_and_correct_child_pavement(self):
        (merged,) = chain_ways(
            [
                _source_way(1, [0, 1, 2], name='Oak', highway='footway', pavement=True),
                _source_way(2, [2, 3, 4], name='Birch', pavement=False),
            ]
        )
        self.assertFalse(merged['pavement'])
        children = process.split_ways_at_direction_changes([merged], [0, 10, 20, 10, 0])
        self.assertEqual([list(way['nodes']) for way in children], [[0, 1, 2], [2, 3, 4]])
        self.assertEqual([way['pavement'] for way in children], [True, False])
        self.assertEqual([way['name'] for way in children], ['Oak', 'Birch'])
        self.assertEqual([way['highway'] for way in children], ['footway', 'path'])
        self.assertEqual([[part['way_id'] for part in way['source_parts']] for way in children], [[1], [2]])
        self.assertEqual(
            [(way['source_parts'][0]['start'], way['source_parts'][0]['end']) for way in children], [(0, 2), (0, 2)]
        )

    def test_join_and_direction_ids_round_trip_db_and_way_tiles(self):
        first = _source_way(7, [0, 1, 2, 3])
        second = _source_way(7, [4, 5])
        second['source_parts'][0].update(source_start=5, source_end=6)
        merged = chain_ways([second, first])
        children = process.split_ways_at_direction_changes(merged, [0, 40, 80, 40, 100, 140])
        self.assertEqual([way['id'] for way in children], ['7_j0_0', '7_j0_1', '7_j1'])
        latitudes, longitudes, elevations = [0] * 6, [0, 0.003, 0.006, 0.009, 0.03, 0.033], [0, 40, 80, 40, 100, 140]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            db = process.open_climbs_db(path / 'climbs.db')
            try:
                for way in children:
                    features = process.way_features(way, latitudes, longitudes, elevations)
                    process.annotate_way_stats(features)
                    process.write_climb_row(db, features, way, latitudes, longitudes)
                db.commit()
                self.assertEqual(
                    db.execute(
                        'SELECT c.way_id FROM climbs c JOIN way_geometry g USING(way_id) ORDER BY c.way_id'
                    ).fetchall(),
                    [('7_j0_0',), ('7_j0_1',), ('7_j1',)],
                )
            finally:
                db.close()
            process.build_way_tiles_geojson(path / 'climbs.db', path / 'ways.geojson')
            collection = json.loads((path / 'ways.geojson').read_text())
            self.assertEqual(
                {feature['properties']['wayId'] for feature in collection['features']}, {'7_j0_0', '7_j0_1', '7_j1'}
            )


STEP_LAT = 0.00045


def _profile_way(elevations, way_id='9', step_lat=STEP_LAT):
    count = len(elevations)
    way = {'id': way_id, 'name': 'Core Hill', 'highway': 'tertiary', 'nodes': list(range(count)), 'pavement': False}
    return way, [51.0 + i * step_lat for i in range(count)], [-2.6] * count, elevations


def _ramp(start, steps, rise_per_step):
    return [start + i * rise_per_step for i in range(1, steps + 1)]


class TrimWaysToClimbCoresTest(unittest.TestCase):
    def test_native_boundaries_recover_grove_avenue(self):
        fixture = json.loads((Path(__file__).parent / 'fixtures/grove-avenue.json').read_text())
        coordinates = np.array(fixture['coordinates'])
        elevations = np.array(fixture['elevations'], dtype=np.float32)
        way: Way = {
            'id': 'grove',
            'name': 'Grove Avenue',
            'highway': 'residential',
            'pavement': True,
            'nodes': list(range(len(elevations))),
        }
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            pieces = process.trim_ways_to_climb_cores([way], coordinates[:, 1], coordinates[:, 0], elevations)
            database = Path(temporary) / 'climbs.db'
            build_climbs_database(pieces, coordinates[:, 1], coordinates[:, 0], elevations, database)
            with closing(sqlite3.connect(database)) as db:
                rows = db.execute('SELECT dist_m,avg_grad FROM climbs').fetchall()
        self.assertEqual(rows, [(364.3, 5.02)])

    def test_uneven_native_boundaries_are_direction_stable(self):
        distances = np.array([0, 13, 68, 101, 158, 219, 300, 405, 500], dtype=float)
        latitudes = np.zeros(len(distances))
        longitudes = distances / 6371000 * 180 / np.pi
        elevations = np.interp(distances, [0, 100, 400, 500], [0, 0, 30, 30])
        selected = []
        for nodes in (list(range(9)), list(reversed(range(9)))):
            way: Way = {'id': 'uneven', 'name': 'Uneven', 'highway': 'path', 'pavement': False, 'nodes': nodes}
            with redirect_stdout(StringIO()):
                parts = process.trim_ways_to_climb_cores([way], latitudes, longitudes, elevations)
            climbs = [p for p in parts if p.get('climb', True)]
            self.assertEqual(len(climbs), 1)
            selected.append(sorted(climbs[0]['nodes']))
        self.assertEqual(selected, [list(range(3, 8)), list(range(3, 8))])

    def _trim(self, elevations, step_lat=STEP_LAT):
        way, lat, lon, elev = _profile_way(elevations, step_lat=step_lat)
        with redirect_stdout(StringIO()):
            return process.trim_ways_to_climb_cores([way], lat, lon, elev), way

    def test_flat_ends_are_cut_off_and_never_climbs(self):
        pieces, _ = self._trim([0.0] * 7 + _ramp(0.0, 8, 5.0) + [40.0] * 6)
        climbs = [p for p in pieces if p.get('climb', True)]
        self.assertEqual([(p['id'], list(p['nodes'])) for p in climbs], [('9', list(range(6, 15)))])
        self.assertEqual(
            sorted(list(p['nodes']) for p in pieces if not p.get('climb', True)),
            [list(range(7)), list(range(14, 21))],
        )

    def test_steady_climb_is_unchanged(self):
        pieces, way = self._trim([0.0, *_ramp(0.0, 8, 4.0)])
        self.assertEqual(pieces, [way])

    def test_descending_way_is_trimmed_the_same_way(self):
        pieces, _ = self._trim([40.0] * 7 + _ramp(40.0, 8, -5.0) + [0.0] * 6)
        self.assertEqual([list(p['nodes']) for p in pieces if p.get('climb', True)], [list(range(6, 15))])

    def test_long_plateau_splits_into_two_climbs(self):
        pieces, _ = self._trim([0.0] + _ramp(0.0, 6, 5.0) + [30.0] * 24 + _ramp(30.0, 6, 5.0))
        climbs = [p for p in pieces if p.get('climb', True)]
        self.assertEqual([list(p['nodes']) for p in climbs], [list(range(7)), list(range(30, 37))])
        self.assertEqual([p['id'] for p in climbs], ['9', '9_c1'])

    def test_core_below_climb_minimum_leaves_no_climb(self):
        pieces, way = self._trim([0.0] * 3 + [6.0] * 5)
        self.assertEqual(len(pieces), 1)
        self.assertFalse(pieces[0]['climb'])
        self.assertEqual((pieces[0]['id'], list(pieces[0]['nodes'])), (way['id'], list(way['nodes'])))

    def test_short_steep_core_keeps_enough_shoulder_to_be_a_climb(self):
        pieces, _ = self._trim([0.0, 0.0, 0.0, 10.0, 20.0, 20.0, 20.0])
        (climb,) = [p for p in pieces if p.get('climb', True)]
        self.assertEqual(len(climb['nodes']), 5)
        self.assertTrue({2, 3, 4} <= set(climb['nodes']))

    def test_climb_of_exactly_the_minimum_length_is_kept(self):
        pieces, way = self._trim([0.0, *_ramp(0.0, 8, 2.0)], step_lat=25 / 111_194.93)
        self.assertEqual(pieces, [way])

    def test_way_with_missing_elevations_is_unchanged(self):
        pieces, way = self._trim([0.0] * 7 + _ramp(0.0, 8, 5.0) + [float('nan')] + [40.0] * 5)
        self.assertEqual(pieces, [way])

    def test_only_the_core_is_written_to_the_climbs_database(self):
        way, lat, lon, elev = _profile_way([0.0] * 7 + _ramp(0.0, 8, 5.0) + [40.0] * 6)
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            db_path = Path(temporary) / 'climbs.db'
            pieces = process.trim_ways_to_climb_cores([way], lat, lon, elev)
            build_climbs_database(pieces, lat, lon, elev, db_path)
            with closing(sqlite3.connect(db_path)) as db:
                ((way_id, dist_m, avg_grad),) = db.execute('SELECT way_id, dist_m, avg_grad FROM climbs').fetchall()
        self.assertEqual(way_id, '9')
        self.assertAlmostEqual(dist_m, 400, delta=2)
        self.assertAlmostEqual(avg_grad, 10, delta=0.1)

    def _stored_climbs(self, elevations, step_lat=STEP_LAT):
        way, lat, lon, elev = _profile_way(elevations, step_lat=step_lat)
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            db_path = Path(temporary) / 'climbs.db'
            pieces = process.trim_ways_to_climb_cores([way], lat, lon, elev)
            build_climbs_database(pieces, lat, lon, elev, db_path)
            with closing(sqlite3.connect(db_path)) as db:
                stored = sorted(row[0] for row in db.execute('SELECT way_id FROM climbs'))
        return sorted(p['id'] for p in pieces if p.get('climb', True)), stored

    def test_every_kept_core_is_stored(self):
        rng = random.Random(7)
        for _ in range(60):
            elevations = [0.0]
            for _ in range(rng.randint(5, 60)):
                elevations.append(elevations[-1] + rng.uniform(-1.5, 4.0))
            with self.subTest(elevations=elevations):
                kept, stored = self._stored_climbs(elevations, rng.uniform(10, 60) / 111_194.93)
                self.assertEqual(kept, stored)

    def test_long_gentle_road_trims_quickly(self):
        started = time.monotonic()
        pieces, _ = self._trim([i * 1.0 for i in range(1601)], step_lat=25 / 111_194.93)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual([p.get('climb', True) for p in pieces], [False])
