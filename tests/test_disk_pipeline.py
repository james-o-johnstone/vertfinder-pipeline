import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
from rasterio.transform import from_origin

from tests.test_elevation_sources import write_tile
from tests.test_way_chaining import _way
from vertfinder_pipeline import process
from vertfinder_pipeline.disk_chaining import build_chains
from vertfinder_pipeline.disk_graph import GraphStore


def database_rows(path):
    with closing(sqlite3.connect(path)) as db:
        return (
            db.execute('SELECT * FROM climbs ORDER BY way_id').fetchall(),
            [
                (identifier, json.loads(geometry))
                for identifier, geometry in db.execute('SELECT * FROM way_geometry ORDER BY way_id')
            ],
        )


class DiskPipelineTest(unittest.TestCase):
    def test_viewfinder_continuation_rejects_changed_sampled_tile(self):
        from tests.test_viewfinder import hgt_bytes
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations

        tile = self.root / 'N51W003.hgt'
        tile.write_bytes(hgt_bytes())
        with GraphStore(self.root / 'viewfinder.db', min_free_disk_gib=0) as store:
            store.db.execute('INSERT INTO nodes(id,latitude,longitude) VALUES (1,51.5,-2.5)')
            store.db.commit()
            sample_graph_elevations(store, self.root, elevation_source='viewfinder')
            store.db.execute('INSERT INTO nodes(id,latitude,longitude) VALUES (2,51.5,-2.5)')
            store.db.commit()
            with tile.open('r+b') as file:
                file.write(b'\x00\x01')
            with self.assertRaisesRegex(ValueError, 'tile.*changed|changed.*tile'):
                sample_graph_elevations(store, self.root, elevation_source='viewfinder')

    def test_interrupted_sampling_retains_committed_batches(self):
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations
        from vertfinder_pipeline.elevation_sources import CopernicusSampler

        write_tile(self.root)
        with GraphStore(self.root / 'interrupted.db', min_free_disk_gib=0) as store:
            store.db.executemany(
                'INSERT INTO nodes(id,latitude,longitude) VALUES (?,?,?)', [(1, 51.5, -2.5), (2, 51.5, -2.5)]
            )
            store.db.commit()
            actual = CopernicusSampler.sample
            calls = 0

            def interrupted(sampler, lat, lon):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError('interrupted')
                return actual(sampler, lat, lon)

            with patch.object(CopernicusSampler, 'sample', interrupted):
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    sample_graph_elevations(store, self.root, batch_size=1, cache_bytes=32)
            self.assertEqual(list(store.db.execute('SELECT elevation FROM nodes ORDER BY id')), [(15,), (None,)])
            result = sample_graph_elevations(store, self.root, batch_size=1, cache_bytes=32)
            self.assertEqual(result['reused_elevation_nodes'], 1)
            self.assertEqual(result['sampled_elevation_nodes'], 1)

    def test_failed_batch_rolls_back_before_continuation(self):
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations

        write_tile(self.root)
        graph = self.root / 'rollback.db'
        with GraphStore(graph, min_free_disk_gib=0) as store:
            store.db.executemany(
                'INSERT INTO nodes(id,latitude,longitude) VALUES (?,?,?)', [(1, 51.5, -2.5), (2, 51.5, -2.5)]
            )
            store.db.execute(
                "CREATE TRIGGER stop_update BEFORE UPDATE ON nodes WHEN NEW.id=2 BEGIN SELECT RAISE(ABORT,'stop'); END"
            )
            store.db.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                sample_graph_elevations(store, self.root, batch_size=2, cache_bytes=32)
        with GraphStore(graph, min_free_disk_gib=0) as store:
            self.assertEqual(list(store.db.execute('SELECT elevation FROM nodes ORDER BY id')), [(None,), (None,)])
            store.db.execute('DROP TRIGGER stop_update')
            store.db.commit()
            result = sample_graph_elevations(store, self.root, batch_size=2, cache_bytes=32)
            self.assertEqual(result['reused_elevation_nodes'], 0)
            self.assertEqual(result['valid_elevation_nodes'], 2)

    def test_continuation_preserves_finite_heights_including_zero(self):
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations

        write_tile(self.root)
        with GraphStore(self.root / 'resume.db', batch_size=1, min_free_disk_gib=0) as store:
            store.db.executemany(
                'INSERT INTO nodes VALUES (?,?,?,?)', [(1, 51.5, -2.5, 0), (2, 51.5, -2.5, 123), (3, 51.5, -2.5, None)]
            )
            counts = sample_graph_elevations(store, self.root, batch_size=2, cache_bytes=32)
            self.assertEqual(list(store.db.execute('SELECT elevation FROM nodes ORDER BY id')), [(0,), (123,), (15,)])
            self.assertEqual(counts['valid_elevation_nodes'], 3)
            self.assertEqual(counts['missing_elevation_nodes'], 0)
            self.assertEqual(counts['reused_elevation_nodes'], 2)
            self.assertEqual(counts['sampled_elevation_nodes'], 1)
            again = sample_graph_elevations(store, self.root, batch_size=2, cache_bytes=32)
            self.assertEqual(again['sampled_elevation_nodes'], 0)
            self.assertEqual(again['reused_elevation_nodes'], 3)

    def test_existing_nodata_is_resampled_and_final_counts_cover_whole_graph(self):
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations

        write_tile(self.root, values=((0, -9999), (20, 30)), nodata=-9999)
        with GraphStore(self.root / 'nodata.db', batch_size=1, min_free_disk_gib=0) as store:
            store.db.executemany('INSERT INTO nodes VALUES (?,?,?,?)', [(1, 51.75, -2.75, 0), (2, 51.75, -2.25, None)])
            counts = sample_graph_elevations(store, self.root, batch_size=1, cache_bytes=32)
            self.assertEqual(counts['valid_elevation_nodes'], 1)
            self.assertEqual(counts['missing_elevation_nodes'], 1)
            self.assertEqual(counts['sampled_elevation_nodes'], 1)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def compare(self, ways, lat, lon, elevations):
        from vertfinder_pipeline.disk_pipeline import write_graph_climbs

        with redirect_stdout(StringIO()):
            expected = process.split_ways_at_direction_changes(process.merge_connected_ways(ways), elevations)
            split_count = len(expected)
            expected = process.trim_ways_to_climb_cores(expected, lat, lon, elevations)
            process.build_climbs_database(expected, lat, lon, elevations, self.root / 'reference.db')
            with GraphStore(self.root / 'graph.db', batch_size=1, min_free_disk_gib=0) as store:
                store.db.executemany(
                    'INSERT INTO nodes VALUES (?,?,?,?)',
                    ((i, lat[i], lon[i], float(elevations[i])) for i in range(len(lat))),
                )
                build_chains(store, ways)
                result = write_graph_climbs(store, self.root / 'actual.db')
        self.assertEqual(database_rows(self.root / 'actual.db'), database_rows(self.root / 'reference.db'))
        self.assertEqual(result['split_ways'], split_count)
        return result

    def test_flat_approaches_do_not_hide_a_qualifying_core(self):
        result = self.compare(
            [_way(1, list(range(8)))],
            [0.0] * 8,
            [i * 0.001 for i in range(8)],
            np.array([0, 0, 0, 10, 20, 30, 30, 30], dtype=np.float32),
        )
        self.assertEqual(result['hill_count'], 1)
        rows, _ = database_rows(self.root / 'actual.db')
        self.assertLess(rows[0][3], 700)

    def test_streamed_database_matches_reference(self):
        ways = [
            _way(1, [0, 1, 2], name='Coast'),
            _way(2, [2, 3], highway='steps'),
            _way(3, [3, 4, 5]),
            _way(10, [6, 7, 8], highway='residential'),
        ]
        self.compare(
            ways,
            [50.0] * 9,
            [-5 + i * 0.002 for i in range(9)],
            np.array([0, 10, 20, 30, 18, 7, 0, np.nan, 30], dtype=np.float32),
        )

    def test_output_database_is_opened_once(self):
        result = self.compare(
            [_way(1, [0, 1]), _way(2, [2, 3])],
            [50.0] * 4,
            [-5, -4.996, -4.99, -4.986],
            np.array([0, 30, 0, 30], dtype=np.float32),
        )
        self.assertEqual(result['hill_count'], 2)

    def test_single_long_chain_preserves_all_edges_and_ids(self):
        count = 5000
        ways = [_way(i + 1, [i, i + 1]) for i in range(count)]
        result = self.compare(
            ways,
            [50.0] * (count + 1),
            [-5 + i * 0.00001 for i in range(count + 1)],
            np.arange(count + 1, dtype=np.float32),
        )
        self.assertEqual(result['hill_count'], 1)

    def test_elevation_batch_boundaries_preserve_seam_samples(self):
        from vertfinder_pipeline.disk_pipeline import sample_graph_elevations
        from vertfinder_pipeline.elevation_sources import lookup_copernicus_elevations

        write_tile(self.root, lat=50, values=((7, 8), (9, 10)), transform=from_origin(-3.25, 51.25, 0.5, 0.5))
        write_tile(self.root, lon=-2, values=((40, 50), (60, 70)), transform=from_origin(-2.25, 52.25, 0.5, 0.5))
        write_tile(self.root, values=((70, 70), (70, 70)), transform=from_origin(-3.25, 52.25, 0.5, 0.5))
        lat, lon = [51.0, 51.5, 51.75], [-3.0, -2.1, -2.3]
        expected = lookup_copernicus_elevations(lat, lon, self.root)
        for size in (1, 4096):
            with GraphStore(self.root / f'graph-{size}.db', batch_size=size, min_free_disk_gib=0) as store:
                store.db.executemany(
                    'INSERT INTO nodes(id,latitude,longitude) VALUES (?,?,?)', ((i, lat[i], lon[i]) for i in range(3))
                )
                counts = sample_graph_elevations(store, self.root, batch_size=size)
                actual = np.array(
                    [e for (e,) in store.db.execute('SELECT elevation FROM nodes ORDER BY id')], dtype=np.float32
                )
                np.testing.assert_array_equal(actual, expected)
                self.assertEqual(counts['valid_elevation_nodes'], 3)
                self.assertEqual(counts['missing_elevation_nodes'], 0)
