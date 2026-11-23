import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.test_coverage_geometry import rectangle
from tests.test_osm_extract import TIMESTAMP, write_pbf
from vertfinder_pipeline import files, processing_groups
from vertfinder_pipeline.files import read_json
from vertfinder_pipeline.regional_build import load_manifest


class ProcessingGroupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        for name, nodes, ways in [
            ('a', {1: (0, 0), 2: (0, 0.01)}, [(101, [1, 2], {'highway': 'path'})]),
            ('b', {2: (0, 0.01), 3: (0, 0.02)}, [(102, [2, 3], {'highway': 'path'})]),
            ('c', {4: (1, 1), 5: (1, 1.01)}, [(103, [4, 5], {'highway': 'path'})]),
        ]:
            write_pbf(self.root / f'{name}.osm.pbf', nodes, ways)
        (self.root / 'coverage.json').write_text(json.dumps(rectangle(-2, -2, 2, 2)))
        self.regions: dict[str, Any] = {
            'version': 1,
            'output_root': 'old-builds',
            'elevation_cache': 'cache',
            'min_free_disk_gib': 0,
            'regions': [
                {
                    'id': name,
                    'osm_file': f'{name}.osm.pbf',
                    'provider': 'fixture',
                    'extract': name,
                    'snapshot': TIMESTAMP,
                    **({'coverage': 'coverage.json'} if name != 'a' else {}),
                }
                for name in ('a', 'b', 'c')
            ],
        }
        self.region_path = self.root / 'regions.json'
        self.region_path.write_text(json.dumps(self.regions))
        self.path = self.root / 'groups.json'
        self.config: dict[str, Any] = {
            'version': 1,
            'regions_manifest': 'regions.json',
            'expected_timestamp': TIMESTAMP,
            'output_root': 'prepared',
            'build_output_root': 'builds',
            'output_manifest': 'compiled.json',
            'min_free_disk_gib': 0,
            'groups': [{'id': 'joint', 'members': ['a', 'b']}, {'id': 'single', 'members': ['c']}],
        }

    def save(self):
        self.path.write_text(json.dumps(self.config))

    def prepare(self):
        self.save()
        return processing_groups.prepare_groups(self.path)

    def test_member_accounting_and_root_aliases_are_rejected_before_outputs(self):
        mutations: list[tuple[dict[str, Any]]] = [
            ({'groups': [{'id': 'joint', 'members': ['a', 'b']}]},),
            ({'groups': [{'id': 'joint', 'members': ['a', 'b', 'c', 'missing']}]},),
            ({'groups': [{'id': 'joint', 'members': ['a', 'b']}, {'id': 'single', 'members': ['b', 'c']}]},),
            ({'output_root': '.'},),
            ({'build_output_root': 'prepared/builds'},),
            ({'output_manifest': 'groups.json'},),
            ({'extra': True},),
        ]
        original = copy.deepcopy(self.config)
        for (change,) in mutations:
            self.config = {**original, **change}
            self.save()
            with self.subTest(change=change), self.assertRaises(ValueError):
                processing_groups.load_group_manifest(self.path)
        self.assertFalse((self.root / 'prepared').exists())

    def test_prepares_joint_and_references_single_with_correct_coverage_and_reuse(self):
        result = self.prepare()
        compiled = read_json(self.root / 'compiled.json')
        regions = {region['id']: region for region in compiled['regions']}
        self.assertEqual(len(regions), 2)
        self.assertNotIn('coverage', regions['joint'])
        self.assertEqual(regions['single']['osm_file'], str(self.root / 'c.osm.pbf'))
        self.assertEqual(regions['single']['coverage'], str(self.root / 'coverage.json'))
        self.assertEqual(compiled['max_rss_gib'], 6)
        self.assertEqual({region['provider'] for region in compiled['regions']}, {'fixture'})
        self.assertEqual(result['status'], 'completed')
        again = self.prepare()
        self.assertEqual(again['groups']['joint']['status'], 'reused')
        self.assertEqual(again['audit']['status'], 'reused')

    def test_multiple_members_sharing_one_premerged_input_reference_it_directly(self):
        union = self.root / 'existing-union.osm.pbf'
        write_pbf(
            union,
            {1: (0, 0), 2: (0, 0.01), 3: (0, 0.02)},
            [(101, [1, 2], {'highway': 'path'}), (102, [2, 3], {'highway': 'path'})],
        )
        for member in self.regions['regions'][:2]:
            member['osm_file'] = str(union)
        self.region_path.write_text(json.dumps(self.regions))
        result = self.prepare()
        self.assertEqual(result['groups']['joint']['osm_file'], str(union))
        self.assertEqual(result['groups']['joint']['status'], 'referenced')
        self.assertNotIn('coverage', result['groups']['joint'])

    def test_compiled_manifest_preserves_explicit_elevation_source(self):
        self.regions['elevation_source'] = 'copernicus'
        self.region_path.write_text(json.dumps(self.regions))
        self.prepare()
        compiled = load_manifest(self.root / 'compiled.json')
        self.assertEqual(compiled['elevation_source'], 'copernicus')

    def test_compiled_manifest_records_default_elevation_source(self):
        self.prepare()
        compiled = read_json(self.root / 'compiled.json')
        self.assertEqual(compiled.get('elevation_source'), 'viewfinder')

    def test_conflicting_ownership_leaves_previous_compiled_manifest_intact(self):
        self.prepare()
        before = (self.root / 'compiled.json').read_bytes()
        self.config['groups'] = [{'id': name, 'members': [name]} for name in ('a', 'b', 'c')]
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.assertEqual((self.root / 'compiled.json').read_bytes(), before)

    def test_changed_sources_or_corrupt_merged_output_create_fresh_attempts(self):
        result = self.prepare()
        previous = result['groups']['joint']['osm_file']
        Path(previous).write_bytes(b'corrupt')
        result = self.prepare()
        self.assertNotEqual(previous, result['groups']['joint']['osm_file'])
        previous = result['groups']['joint']['osm_file']
        (self.root / 'b.osm.pbf').unlink()
        write_pbf(
            self.root / 'b.osm.pbf',
            {2: (0, 0.01), 3: (0, 0.02)},
            [(102, [2, 3], {'highway': 'path', 'name': 'Changed'})],
        )
        self.assertNotEqual(previous, self.prepare()['groups']['joint']['osm_file'])

    def test_unowned_or_symlinked_compiled_outputs_are_preserved(self):
        output = self.root / 'compiled.json'
        target = self.root / 'keep.json'
        target.write_text('{"keep":true}')
        output.symlink_to(target)
        self.save()
        with self.assertRaises(ValueError):
            processing_groups.load_group_manifest(self.path)
        self.assertEqual(target.read_text(), '{"keep":true}')
        output.unlink()
        output.write_text('{"keep":true}')
        with self.assertRaises(ValueError):
            processing_groups.load_group_manifest(self.path)
        self.assertEqual(output.read_text(), '{"keep":true}')

    def test_source_edit_during_reuse_validation_cannot_publish(self):
        self.prepare()
        before = (self.root / 'compiled.json').read_bytes()
        original = processing_groups._merge_valid
        changed = False

        def mutate(*args):
            nonlocal changed
            result = original(*args)
            if result and not changed:
                changed = True
                path = self.root / 'b.osm.pbf'
                path.unlink()
                write_pbf(path, {2: (0, 0.01), 3: (0, 0.02)}, [(102, [2, 3], {'highway': 'path', 'name': 'Changed'})])
            return result

        with patch('vertfinder_pipeline.processing_groups._merge_valid', side_effect=mutate):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertTrue(changed)
        self.assertEqual((self.root / 'compiled.json').read_bytes(), before)

    def test_nonobject_cached_reports_are_rebuilt(self):
        result = self.prepare()
        previous = result['groups']['joint']['osm_file']
        Path(previous + '.report.json').write_text('[]')
        (Path(result['audit']['attempt']) / 'report.json').write_text('null')
        result = self.prepare()
        self.assertNotEqual(previous, result['groups']['joint']['osm_file'])
        self.assertEqual(result['audit']['status'], 'built')

    def test_nonobject_audit_report_is_rebuilt(self):
        result = self.prepare()
        previous = result['audit']['attempt']
        (Path(previous) / 'report.json').write_text('null')
        result = self.prepare()
        self.assertNotEqual(previous, result['audit']['attempt'])
        self.assertEqual(result['groups']['joint']['status'], 'reused')

    def test_manifest_edit_between_parse_and_initial_state_is_rejected(self):
        original = processing_groups._input_state
        changed = False

        def mutate(config):
            nonlocal changed
            if not changed:
                changed = True
                value = read_json(self.path)
                value['groups'][0]['id'] = 'renamed-joint'
                self.path.write_text(json.dumps(value))
            return original(config)

        with patch('vertfinder_pipeline.processing_groups._input_state', side_effect=mutate):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertFalse((self.root / 'compiled.json').exists())

    def test_region_manifest_edit_between_parse_and_initial_state_is_rejected(self):
        original = processing_groups._input_state
        changed = False

        def mutate(config):
            nonlocal changed
            if not changed:
                changed = True
                value = read_json(self.region_path)
                value['regions'][0]['extract'] = 'changed-description'
                self.region_path.write_text(json.dumps(value))
            return original(config)

        with patch('vertfinder_pipeline.processing_groups._input_state', side_effect=mutate):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertFalse((self.root / 'compiled.json').exists())

    def test_recipe_edit_after_audit_blocks_publication(self):
        self.prepare()
        before = (self.root / 'compiled.json').read_bytes()
        original_hash = files.hash_file
        original_audit = processing_groups._audit
        changed = False

        def hash_recipe(path):
            digest = original_hash(path)
            return 'f' * 64 if changed and Path(path).name == 'osm_extract.py' else digest

        def change_after_audit(*args):
            nonlocal changed
            result = original_audit(*args)
            changed = True
            return result

        with (
            patch('vertfinder_pipeline.osm_extract.hash_file', side_effect=hash_recipe),
            patch('vertfinder_pipeline.processing_groups._audit', side_effect=change_after_audit),
        ):
            with self.assertRaises(RuntimeError):
                self.prepare()
        self.assertEqual((self.root / 'compiled.json').read_bytes(), before)

    def test_later_ownership_failure_preserves_previous_group_pointer(self):
        self.prepare()
        pointer = self.root / 'prepared/groups/joint/completed.json'
        before = pointer.read_bytes()
        (self.root / 'b.osm.pbf').unlink()
        write_pbf(
            self.root / 'b.osm.pbf',
            {2: (0, 0.01), 3: (0, 0.02)},
            [(102, [2, 3], {'highway': 'path', 'name': 'Changed'})],
        )
        (self.root / 'c.osm.pbf').unlink()
        write_pbf(self.root / 'c.osm.pbf', {1: (0, 0), 5: (1, 1.01)}, [(103, [1, 5], {'highway': 'path'})])
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.assertEqual(pointer.read_bytes(), before)
        candidate = read_json(pointer.with_name('candidate.json'))
        (self.root / 'c.osm.pbf').unlink()
        write_pbf(self.root / 'c.osm.pbf', {4: (1, 1), 5: (1, 1.01)}, [(103, [4, 5], {'highway': 'path'})])
        result = self.prepare()
        self.assertEqual(result['groups']['joint']['status'], 'reused')
        self.assertEqual(read_json(pointer)['attempt'], candidate['attempt'])
