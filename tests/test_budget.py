import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, suppress
from io import StringIO
from pathlib import Path

from vertfinder_pipeline import budget


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.record = self.root / 'record.json'
        self.log = self.root / 'logs' / 'stage.log'

    def arguments(self, body, max_rss_gib=6):
        return [
            '--record',
            str(self.record),
            '--log',
            str(self.log),
            '--max-rss-gib',
            str(max_rss_gib),
            '--min-free-disk-gib',
            '0',
            '--',
            sys.executable,
            '-c',
            body,
        ]

    def assert_dead(self, pid):
        deadline = time.monotonic() + 5
        while True:
            state = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith('Z'):
                return
            if time.monotonic() >= deadline:
                self.fail(f'Owned process still live: {pid} {state}')
            time.sleep(0.05)

    def test_success_merges_resources_into_record(self):
        body = f'import json; print("stage output"); open({str(self.record)!r}, "w").write(json.dumps({{"a": 1}}))'
        self.log.parent.mkdir()
        self.log.write_text('previous attempt')
        self.assertEqual(budget.main(self.arguments(body)), 0)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['a'], 1)
        self.assertEqual(record['resources']['exit_code'], 0)
        self.assertGreater(record['resources']['peak_rss_bytes'], 0)
        self.assertEqual(self.log.read_text().strip(), 'stage output')

    def test_child_failure_returns_its_exit_code(self):
        self.assertEqual(budget.main(self.arguments('raise SystemExit(3)')), 3)
        self.assertFalse(self.record.exists())

    def test_rss_breach_returns_nonzero_and_records_stop_reason(self):
        body = (
            'import time\ndata=bytearray(128*1024*1024)\nfor i in range(0,len(data),4096): data[i]=1\ntime.sleep(30)\n'
        )
        stderr = StringIO()
        with redirect_stderr(stderr):
            code = budget.main(self.arguments(body, max_rss_gib=0.0625))
        self.assertEqual(code, 1)
        self.assertIn('rss_limit', stderr.getvalue())
        self.assertIn('Stage stopped: rss_limit', self.log.read_text())

    def test_disk_reserve_before_start_writes_reason_to_log(self):
        arguments = self.arguments('raise SystemExit(0)')
        arguments[arguments.index('--min-free-disk-gib') + 1] = '1e12'
        with redirect_stderr(StringIO()):
            self.assertEqual(budget.main(arguments), 1)
        self.assertIn('disk_reserve', self.log.read_text())

    def test_sigterm_terminates_child_group(self):
        marker = self.root / 'pid'
        body = f'import os,time\nopen({str(marker)!r},"w").write(str(os.getpid()))\ntime.sleep(60)\n'
        parent = subprocess.Popen(
            [sys.executable, '-m', 'vertfinder_pipeline.budget', *self.arguments(body)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            parent.send_signal(signal.SIGTERM)
            parent.communicate(timeout=15)
            self.assertNotEqual(parent.returncode, 0)
            self.assert_dead(int(marker.read_text()))
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.communicate(timeout=5)
            if marker.exists():
                with suppress(ProcessLookupError):
                    os.killpg(int(marker.read_text()), signal.SIGKILL)
