import json
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path

from tests.osm_fixtures import build_climbs_database
from vertfinder_pipeline import process, regional_artifacts
from vertfinder_pipeline.models import Way

ROOT = Path(__file__).resolve().parents[1]


class ArtifactFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.database = self.root / 'climbs.db'
        self.geojson = self.root / 'gradients-ways.geojson'
        way: Way = {'id': 17, 'nodes': [0, 1, 2], 'highway': 'path', 'name': 'Hill', 'pavement': False}
        with redirect_stdout(StringIO()):
            build_climbs_database([way], [51, 51, 51], [-2, -1.995, -1.990], [0, 50, 100], self.database)
            process.build_way_tiles_geojson(self.database, self.geojson)

    def execute(self, statement):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(statement)


class ArtifactValidationTest(ArtifactFixture):
    def test_real_database_and_way_geojson_validate(self):
        self.assertEqual(regional_artifacts.validate_database(self.database)['hill_count'], 1)
        self.assertEqual(regional_artifacts.validate_way_geojson(self.geojson, self.database)['tile_features'], 1)

    def test_short_staircase_database_validates(self):
        database = self.root / 'stairs.db'
        way: Way = {'id': 18, 'nodes': [0, 1, 2, 3], 'highway': 'steps', 'name': '', 'pavement': False}
        with redirect_stdout(StringIO()):
            build_climbs_database(
                [way], [51.44, 51.440195, 51.44039, 51.440585], [-2.58] * 4, [0, 10, 20, 30], database
            )
        self.assertEqual(regional_artifacts.validate_database(database)['hill_count'], 1)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('UPDATE climbs SET has_steps=0')
        with self.assertRaises(ValueError):
            regional_artifacts.validate_database(database)

    def test_orphan_and_mismatched_rtree_rows_are_rejected(self):
        for statement in [
            'DELETE FROM way_geometry',
            'DELETE FROM climbs_rtree',
            'UPDATE climbs_rtree SET min_lat=0,max_lat=0',
            "INSERT INTO way_geometry VALUES ('orphan','[]')",
        ]:
            with self.subTest(statement=statement):
                backup = self.database.read_bytes()
                self.execute(statement)
                with self.assertRaises(ValueError):
                    regional_artifacts.validate_database(self.database)
                self.database.write_bytes(backup)

    def test_bad_statistics_and_geometry_are_rejected(self):
        statements = [
            'UPDATE climbs SET dist_m=199',
            'UPDATE climbs SET avg_grad=4.9',
            'UPDATE climbs SET lat=100',
            'UPDATE climbs SET avg_grad=1e999',
            'UPDATE climbs SET gap_dist_m=1e999',
            'UPDATE climbs SET gap_dist_m=gap_dist_m+5',
            'UPDATE way_geometry SET geometry=\'[{"coords":[[181,51],[-2,51]],"gradient":8}]\'',
        ]
        for statement in statements:
            with self.subTest(statement=statement):
                backup = self.database.read_bytes()
                self.execute(statement)
                with self.assertRaises(ValueError):
                    regional_artifacts.validate_database(self.database)
                self.database.write_bytes(backup)

    def test_missing_extra_and_changed_tile_features_are_rejected(self):
        original = json.loads(self.geojson.read_text())
        for change in ('missing', 'extra', 'properties', 'geometry', 'duplicate'):
            data = json.loads(json.dumps(original))
            if change == 'missing':
                data['features'] = []
            elif change == 'extra':
                data['features'][0]['properties']['wayId'] = 999
            elif change == 'properties':
                data['features'][0]['properties']['wayDist'] = 200
            elif change == 'geometry':
                data['features'][0]['geometry']['coordinates'][0][0] = -10
            else:
                data['features'].append(data['features'][0])
            self.geojson.write_text(json.dumps(data))
            with self.subTest(change=change), self.assertRaises(ValueError):
                regional_artifacts.validate_way_geojson(self.geojson, self.database)

    def test_disconnected_lines_for_one_hill_are_all_required(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            segments = json.loads(db.execute('SELECT geometry FROM way_geometry').fetchone()[0])
            segments[1]['coords'][0][1] += 0.01
            db.execute('UPDATE way_geometry SET geometry=?', (json.dumps(segments),))
        process.build_way_tiles_geojson(self.database, self.geojson)
        self.assertEqual(regional_artifacts.validate_way_geojson(self.geojson, self.database)['tile_features'], 2)

    def test_empty_attempt_has_explicit_empty_tile_status(self):
        self.execute('DELETE FROM climbs')
        self.execute('DELETE FROM way_geometry')
        self.execute('DELETE FROM climbs_rtree')
        process.build_way_tiles_geojson(self.database, self.geojson)
        report = {
            'status': 'completed',
            'hill_count': 0,
            'tile_features': 0,
            'tile_status': 'empty',
            'artifacts': regional_artifacts.hash_artifacts(self.root, ['climbs.db', 'gradients-ways.geojson']),
        }
        self.assertEqual(regional_artifacts.validate_attempt(self.root, report)['hill_count'], 0)
        (self.root / 'gradients.pmtiles').write_bytes(b'not allowed for empty')
        with self.assertRaises(ValueError):
            regional_artifacts.validate_attempt(self.root, report)

    def test_trailing_or_truncated_geojson_is_rejected(self):
        original = self.geojson.read_text()
        for text in [original[:-1], original + '{}', original.replace('FeatureCollection', 'wrong')]:
            self.geojson.write_text(text)
            with self.assertRaises(ValueError):
                regional_artifacts.validate_way_geojson(self.geojson, self.database)


@unittest.skipUnless(
    shutil.which('tippecanoe') and shutil.which('node') and (ROOT / 'node_modules/pmtiles').exists(),
    'archive integration requires installed tippecanoe, Node and PMTiles',
)
class ArchiveValidationTest(ArtifactFixture):
    def validate(self, path):
        return subprocess.run(
            ['node', str(ROOT / 'src/vertfinder_pipeline/validate_pmtiles.mjs'), str(path)],
            capture_output=True,
            text=True,
        )

    def archive(self):
        path = self.root / 'gradients.pmtiles'
        subprocess.run(
            ['tippecanoe', '-o', str(path), '-Z10', '-z16', '--layer=gradients', str(self.geojson)],
            check=True,
            capture_output=True,
            env={**__import__('os').environ, 'TIPPECANOE_MAX_THREADS': '2'},
        )
        return path

    def test_valid_archive_and_corrupt_header_metadata_directories(self):
        path = self.archive()
        good = path.read_bytes()
        result = self.validate(path)
        self.assertEqual(result.returncode, 0, result.stderr)
        for bad in [
            good[:100],
            good[:127],
            good[: struct.unpack_from('<Q', good, 24)[0] + 1],
            good[: struct.unpack_from('<Q', good, 8)[0] + 1],
        ]:
            path.write_bytes(bad)
            self.assertNotEqual(self.validate(path).returncode, 0)
        corrupt = bytearray(good)
        struct.pack_into('<Q', corrupt, 8, len(good) + 100)
        path.write_bytes(corrupt)
        self.assertNotEqual(self.validate(path).returncode, 0)

    def test_overlapping_or_out_of_zoom_tile_runs_are_rejected(self):
        def varint(value):
            out = bytearray()
            while value >= 128:
                out.append((value & 127) | 128)
                value >>= 7
            return bytes(out + bytes([value]))

        metadata = b'{"vector_layers":[{"id":"gradients"}]}'
        for identifiers, runs in [([349525, 349526], [2, 1]), ([0, 1], [1, 1])]:
            directory = (
                varint(2)
                + varint(identifiers[0])
                + varint(identifiers[1] - identifiers[0])
                + b''.join(varint(run) for run in runs)
                + b'\x01\x01\x01\x02'
            )
            header = bytearray(127)
            header[:8] = b'PMTiles\x03'
            fields = {
                8: 127,
                16: len(directory),
                24: 127 + len(directory),
                32: len(metadata),
                40: 127 + len(directory) + len(metadata),
                48: 0,
                56: 127 + len(directory) + len(metadata),
                64: 2,
                72: sum(runs),
                80: 2,
                88: 2,
            }
            for offset, value in fields.items():
                struct.pack_into('<Q', header, offset, value)
            header[96:102] = bytes([1, 1, 1, 1, 10, 16])
            for offset, value in {
                102: -20000000,
                106: 510000000,
                110: -19900000,
                114: 511000000,
                119: -19950000,
                123: 510500000,
            }.items():
                struct.pack_into('<i', header, offset, value)
            header[118] = 10
            path = self.root / 'invalid.pmtiles'
            path.write_bytes(header + directory + metadata + b'\x00\x00')
            with self.subTest(identifiers=identifiers, runs=runs):
                self.assertNotEqual(self.validate(path).returncode, 0)
