import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class DatasetMetadataTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_old_database_has_unknown_source_not_the_new_default(self):
        from vertfinder_pipeline.dataset_metadata import read_metadata

        database = self.root / 'old.db'
        with closing(sqlite3.connect(database)) as db:
            db.execute('CREATE TABLE climbs(way_id TEXT)')
            db.commit()
        value = read_metadata(database)
        self.assertEqual(value['elevationSources'], [])
        self.assertFalse(value['complete'])

    def test_metadata_round_trips_with_core_model(self):
        from vertfinder_pipeline.dataset_metadata import read_metadata, write_metadata

        database = self.root / 'new.db'
        write_metadata(database, ['viewfinder'])
        self.assertEqual(
            read_metadata(database),
            {'version': 1, 'elevationSources': ['viewfinder'], 'coreModel': 'native-node-v1', 'complete': True},
        )

    def test_merge_keeps_sources_and_unknown_coverage(self):
        from vertfinder_pipeline.dataset_metadata import merge_metadata

        self.assertEqual(
            merge_metadata(
                [
                    {'version': 1, 'elevationSources': ['viewfinder'], 'coreModel': 'native-node-v1', 'complete': True},
                    {'version': 1, 'elevationSources': ['copernicus'], 'coreModel': 'native-node-v1', 'complete': True},
                ]
            )['elevationSources'],
            ['copernicus', 'viewfinder'],
        )
        result = merge_metadata(
            [
                {'version': 1, 'elevationSources': ['viewfinder'], 'coreModel': 'native-node-v1', 'complete': True},
                {'version': 1, 'elevationSources': [], 'coreModel': 'unknown', 'complete': False},
            ]
        )
        self.assertFalse(result['complete'])
        self.assertEqual(result['elevationSources'], ['viewfinder'])
