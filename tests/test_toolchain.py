import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from vertfinder_pipeline import regional_build, toolchain


def _script(path: Path, body: str) -> Path:
    path.write_text('#!/bin/sh\n' + body)
    path.chmod(0o755)
    return path


class NodeExecutableTest(unittest.TestCase):
    def setUp(self):
        toolchain.node_executable.cache_clear()
        self.addCleanup(toolchain.node_executable.cache_clear)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_version_manager_shim_resolves_from_the_checkout_not_the_caller_directory(self):
        checkout_node = _script(self.root / 'checkout-node', 'echo v22.0.0\n')
        bin_dir = self.root / 'shims'
        bin_dir.mkdir()
        _script(
            bin_dir / 'node',
            f'if [ "$(pwd -P)" = "{toolchain.ROOT}" ]; then echo {checkout_node}; else echo /global/node; fi\n',
        )
        with patch.dict(os.environ, {'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}), chdir(self.root):
            self.assertEqual(toolchain.node_executable(), checkout_node)

    def test_missing_node_is_reported_by_name(self):
        with patch.dict(os.environ, {'PATH': str(self.root)}), self.assertRaisesRegex(RuntimeError, 'node'):
            toolchain.node_executable()


class CheckoutTest(unittest.TestCase):
    def test_regional_commands_explain_that_they_need_a_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'regions.json'
            manifest.write_text('{}')
            with (
                patch.object(toolchain, 'ROOT', Path(directory)),
                self.assertRaisesRegex(RuntimeError, 'git checkout'),
            ):
                regional_build.load_manifest(manifest)
