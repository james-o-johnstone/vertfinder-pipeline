import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from vertfinder_pipeline import build_resources


class ResourceMonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def run_child(self, body, **options):
        reserve = options.pop('min_free_disk_gib', 0)
        return build_resources.run_budgeted_child(
            [sys.executable, '-c', body],
            self.root,
            self.root / 'build.log',
            min_free_disk_gib=reserve,
            sample_interval=0.02,
            grace_seconds=0.1,
            **options,
        )

    def assert_dead(self, pid):
        deadline = time.monotonic() + 3
        while True:
            state = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith('Z'):
                return
            if time.monotonic() >= deadline:
                self.fail(f'Owned process still live: {pid} {state}')
            time.sleep(0.02)

    def test_success_preserves_log_exit_code_and_peak(self):
        result = self.run_child('print("real worker output")')
        self.assertEqual(result['exit_code'], 0)
        self.assertGreater(result['peak_rss_bytes'], 0)
        self.assertIsNone(result['stop_reason'])
        self.assertIn('real worker output', (self.root / 'build.log').read_text())

    def test_rss_stop_cleans_descendants_and_preserves_unrelated_process(self):
        marker = self.root / 'pids.json'
        unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            body = (
                'import os,json,subprocess,sys,time\n'
                'child=subprocess.Popen([sys.executable,"-c",'
                '"import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)"])\n'
                f'open({str(marker)!r},"w").write(json.dumps([os.getpid(),child.pid]))\n'
                'data=bytearray(128*1024*1024)\n'
                'for i in range(0,len(data),4096): data[i]=1\n'
                'time.sleep(30)\n'
            )
            result = self.run_child(body, max_rss_gib=0.0625)
            self.assertEqual(result['stop_reason'], 'rss_limit')
            self.assertNotEqual(result['exit_code'], 0)
            self.assertGreater(result['sampled_peak_rss_bytes'], 64 * 1024**2)
            for pid in json.loads(marker.read_text()):
                self.assert_dead(pid)
            self.assertIsNone(unrelated.poll())
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=5)

    def test_disk_stop_is_recorded_even_without_worker_report(self):
        with patch('vertfinder_pipeline.build_resources.free_disk_bytes', side_effect=[10**12, 0]):
            result = self.run_child('import time; time.sleep(30)', min_free_disk_gib=1)
        self.assertEqual(result['stop_reason'], 'disk_reserve')
        self.assertEqual(result['min_free_disk_bytes'], 0)
        self.assertNotEqual(result['exit_code'], 0)

    def test_interrupt_reaps_owned_worker_and_records_observations(self):
        marker = self.root / 'pid'
        observed: dict[str, Any] = {}
        body = (
            'import os,signal,time\n'
            f'open({str(marker)!r},"w").write(str(os.getpid()))\n'
            'time.sleep(.2)\nos.kill(os.getppid(),signal.SIGINT)\ntime.sleep(30)\n'
        )
        with self.assertRaises(KeyboardInterrupt):
            self.run_child(body, observations=observed)
        self.assertEqual(observed['stop_reason'], 'interrupted')
        self.assertNotEqual(observed['exit_code'], 0)
        self.assert_dead(int(marker.read_text()))
