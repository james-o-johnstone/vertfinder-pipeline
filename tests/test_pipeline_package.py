from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PipelineEntrypointTest(unittest.TestCase):
    def test_package_processor_help(self):
        for module in ('pipeline', 'pipeline.process'):
            with self.subTest(module=module):
                result = subprocess.run([sys.executable, '-m', module, '--help'], cwd=ROOT,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('--osm-file', result.stdout)
                self.assertIn('--output-dir', result.stdout)

    def test_script_launchers_work_from_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            for script in ('build-regions.py', 'assemble-regions.py', 'acquire-launch-inputs.py',
                           'prepare-processing-groups.py', 'prepare-launch-extract.py'):
                with self.subTest(script=script):
                    result = subprocess.run([sys.executable, str(ROOT / 'scripts' / script), '--help'],
                                            cwd=directory, capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('usage:', result.stdout)
