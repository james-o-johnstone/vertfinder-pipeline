import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from vertfinder_pipeline import cli

COMMANDS = (
    'process',
    'tiles',
    'download-elevation',
    'places',
    'acquire-sources',
    'prepare-extract',
    'prepare-groups',
    'build-regions',
    'assemble-regions',
)


class CliTest(unittest.TestCase):
    def test_every_command_runs_as_a_module_from_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            for command in COMMANDS:
                with self.subTest(command=command):
                    result = subprocess.run(
                        [sys.executable, '-m', 'vertfinder_pipeline', command, '--help'],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('usage: vertfinder-pipeline', result.stdout)

    def test_process_defaults_to_viewfinder_in_the_current_directory(self):
        args = cli.build_parser().parse_args(['process', '--osm-file', 'input.osm'])
        self.assertEqual((args.elevation_source, args.output_dir, args.elevation_cache), ('viewfinder', Path(), None))

    def test_invalid_arguments_exit_with_usage(self):
        for argv in (
            [],
            ['process'],
            ['process', '--osm-file', 'x', '--elevation-source', 'other'],
            ['download-elevation'],
            ['prepare-extract', '--source', 'a', '--output', 'b'],
            ['build-regions'],
        ):
            with self.subTest(argv=argv), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as raised:
                cli.main(argv)
            self.assertEqual(raised.exception.code, 2)

    def test_command_errors_are_reported_without_a_traceback(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()) as error,
        ):
            code = cli.main(['process', '--osm-file', str(Path(directory) / 'absent.osm'), '--output-dir', directory])
        self.assertEqual(code, 1)
        self.assertEqual(error.getvalue(), f'ValueError: OSM file not found: {Path(directory) / "absent.osm"}\n')

    def test_tiles_on_a_non_sqlite_database_is_reported_without_a_traceback(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()) as error,
        ):
            (Path(directory) / 'climbs.db').write_text('not a database')
            code = cli.main(['tiles', '--output-dir', directory])
        self.assertEqual(code, 1)
        self.assertNotIn('Traceback', error.getvalue())
        self.assertIn('DatabaseError', error.getvalue())

    def test_unexpected_errors_print_a_traceback_and_ask_for_a_report(self):
        with (
            patch('vertfinder_pipeline.process.run_tiles', side_effect=KeyError('wayId')),
            redirect_stderr(StringIO()) as error,
        ):
            code = cli.main(['tiles'])
        self.assertEqual(code, 1)
        self.assertIn('Traceback', error.getvalue())
        self.assertIn("KeyError: 'wayId'", error.getvalue())
        self.assertIn('please report it', error.getvalue())

    def test_debug_prints_tracebacks_for_expected_errors(self):
        with (
            patch('vertfinder_pipeline.process.run_tiles', side_effect=ValueError('Database not found')),
            redirect_stderr(StringIO()) as error,
        ):
            code = cli.main(['--debug', 'tiles'])
        self.assertEqual(code, 1)
        self.assertIn('Traceback', error.getvalue())
        self.assertNotIn('please report it', error.getvalue())
