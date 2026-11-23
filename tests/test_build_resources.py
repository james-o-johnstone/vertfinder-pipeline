import contextlib
import fcntl
import json
import os
import signal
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
        with (self.root / 'lock').open('a') as lock:
            return build_resources.run_budgeted_child(
                [sys.executable, '-c', body],
                self.root,
                self.root / 'build.log',
                lock.fileno(),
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

    def test_inherited_lock_survives_parent_death(self):
        marker = self.root / 'worker.pid'
        lock_path = self.root / 'held.lock'
        worker = (
            'import os,time\n'
            f'os.fstat(int(os.environ["LOCK_FD"]))\nopen({str(marker)!r},"w").write(str(os.getpid()))\n'
            'time.sleep(30)\n'
        )
        parent_code = (
            f'import sys,os,fcntl\nsys.path.insert(0,{str(Path(build_resources.__file__).resolve().parents[1])!r})\n'
            'from vertfinder_pipeline.build_resources import run_budgeted_child\n'
            f'with open({str(lock_path)!r},"a") as lock:\n'
            ' fcntl.flock(lock,fcntl.LOCK_EX)\n os.environ["LOCK_FD"]=str(lock.fileno())\n'
            f' run_budgeted_child([sys.executable,"-c",{worker!r}],{str(self.root)!r},'
            f'{str(self.root / "child.log")!r},lock.fileno(),min_free_disk_gib=0)\n'
        )
        parent = subprocess.Popen([sys.executable, '-c', parent_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pid = None
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline and parent.poll() is None:
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            parent.kill()
            parent.communicate(timeout=5)
            with lock_path.open('a') as competing, self.assertRaises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.communicate(timeout=5)
            if pid:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
