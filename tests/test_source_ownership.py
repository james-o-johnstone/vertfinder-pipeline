import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_osm_extract import TIMESTAMP, write_pbf
from vertfinder_pipeline import regional_build, source_ownership


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.first = self.root / 'first.osm.pbf'
        self.second = self.root / 'second.osm.pbf'
        write_pbf(self.first, {1: (0, 0), 2: (0, 0.01)}, [(101, [1, 2], {'highway': 'path'})])
        write_pbf(self.second, {3: (1, 1), 4: (1, 1.01)}, [(102, [3, 4], {'highway': 'path'})])
        self.groups = [{'id': 'first', 'osm_file': str(self.first)}, {'id': 'second', 'osm_file': str(self.second)}]

    def audit(self):
        return source_ownership.audit_ownership(self.groups, self.root / 'audit.db', TIMESTAMP, 0)

    def test_separated_graphs_have_way_and_node_ownership_counts(self):
        report = self.audit()
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['groups']['first'], {'eligible_ways': 1, 'referenced_nodes': 2})
        self.assertEqual(report['groups']['second'], {'eligible_ways': 1, 'referenced_nodes': 2})

    def test_duplicate_way_id_with_disjoint_nodes_still_requires_regrouping(self):
        self.second.unlink()
        write_pbf(self.second, {3: (1, 1), 4: (1, 1.01)}, [(101, [3, 4], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, 'way.*101.*first.*second'):
            self.audit()

    def test_distinct_ways_sharing_only_a_node_require_regrouping(self):
        self.second.unlink()
        write_pbf(self.second, {2: (0, 0.01), 3: (0, 0.02)}, [(102, [2, 3], {'highway': 'path'})])
        with self.assertRaisesRegex(ValueError, 'node.*2.*first.*second'):
            self.audit()

    def test_within_group_shared_nodes_are_allowed_and_exclusions_do_not_connect_groups(self):
        self.first.unlink()
        write_pbf(
            self.first,
            {1: (0, 0), 2: (0, 0.01), 5: (0, 0.02)},
            [(101, [1, 2], {'highway': 'path'}), (105, [2, 5], {'highway': 'path'})],
        )
        self.second.unlink()
        write_pbf(
            self.second,
            {2: (0, 0.01), 3: (1, 1), 4: (1, 1.01)},
            [
                (102, [3, 4], {'highway': 'path'}),
                (106, [2, 3], {'highway': 'steps', 'foot': 'no'}),
                (107, [2, 3], {'highway': 'path', 'foot': 'no'}),
                (108, [2, 3], {'highway': 'path', 'sac_scale': 'alpine_hiking'}),
            ],
        )
        report = self.audit()
        self.assertEqual(report['groups']['first'], {'eligible_ways': 2, 'referenced_nodes': 3})
        self.assertEqual(report['groups']['second']['eligible_ways'], 1)

    def test_accessible_steps_sharing_a_path_node_require_regrouping(self):
        self.second.unlink()
        write_pbf(self.second, {2: (0, 0.01), 3: (0, 0.02)}, [(102, [2, 3], {'highway': 'steps'})])
        with self.assertRaisesRegex(ValueError, 'node.*2.*first.*second'):
            self.audit()

    def test_timestamp_mismatch_and_source_edits_do_not_complete(self):
        self.second.unlink()
        write_pbf(
            self.second,
            {3: (1, 1), 4: (1, 1.01)},
            [(102, [3, 4], {'highway': 'path'})],
            timestamp='2026-10-13T20:21:12Z',
        )
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            self.audit()

    def test_output_cannot_overwrite_source(self):
        before = self.first.read_bytes()
        with self.assertRaises(ValueError):
            source_ownership.audit_ownership(self.groups, self.first, TIMESTAMP, 0)
        self.assertEqual(self.first.read_bytes(), before)

    def test_source_edit_during_audit_is_rejected(self):
        original = regional_build.hash_file
        changed = False

        def mutate(path):
            nonlocal changed
            digest = original(path)
            if Path(path) == self.first and not changed:
                changed = True
                self.first.unlink()
                write_pbf(
                    self.first, {1: (0, 0), 2: (0, 0.01)}, [(101, [1, 2], {'highway': 'path', 'name': 'Changed'})]
                )
            return digest

        with patch('vertfinder_pipeline.source_ownership.hash_file', side_effect=mutate):
            with self.assertRaisesRegex(ValueError, '[Ss]ource.*changed'):
                self.audit()
