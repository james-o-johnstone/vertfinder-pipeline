import tempfile
import unittest
from pathlib import Path

from vertfinder_pipeline.code_hash import module_closure, stage_code_hash
from vertfinder_pipeline.toolchain import PACKAGE


class CodeHashTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.package = root / 'vertfinder_pipeline'
        self.package.mkdir()
        (self.package / 'a.py').write_text('from . import b\n\n\ndef run():\n    from .c import thing\n')
        (self.package / 'b.py').write_text('import vertfinder_pipeline.d\n')
        (self.package / 'c.py').write_text('thing = 1\n')
        (self.package / 'd.py').write_text('from vertfinder_pipeline.b import x\n')
        (self.package / 'z.py').write_text('unrelated = 1\n')
        (self.package / 'd.json').write_text('{}')
        self.lock = root / 'uv.lock'
        self.lock.write_text('lock 1')

    def digest(self):
        return stage_code_hash(['a'], data_files=['d.json'], package=self.package, lockfile=self.lock)

    def test_closure_follows_relative_absolute_and_function_level_imports(self):
        names = ['a.py', 'b.py', 'c.py', 'd.py']
        self.assertEqual(module_closure('a', self.package), [self.package / name for name in names])

    def test_hash_changes_when_any_closure_or_data_file_changes(self):
        first = self.digest()
        (self.package / 'z.py').write_text('unrelated = 2\n')
        self.assertEqual(self.digest(), first)
        (self.package / 'c.py').write_text('thing = 2\n')
        second = self.digest()
        self.assertNotEqual(second, first)
        (self.package / 'd.json').write_text('{"a": 1}')
        self.assertNotEqual(self.digest(), second)

    def test_hash_changes_with_lockfile(self):
        first = self.digest()
        self.lock.write_text('lock 2')
        self.assertNotEqual(self.digest(), first)

    def test_real_stage_closures(self):
        names = {path.name for path in module_closure('disk_pipeline')}
        self.assertLessEqual(
            {'process.py', 'gap_model.py', 'elevation_sources.py', 'viewfinder.py', 'dataset_metadata.py'}, names
        )
        self.assertTrue(all(path.parent == PACKAGE for path in module_closure('disk_pipeline')))
