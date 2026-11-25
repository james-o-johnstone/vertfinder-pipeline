"""Process-group resource monitor: samples a child group's RSS and free disk and terminates it on a breach."""

import math
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .files import rss_bytes


def free_disk_bytes(path: str | Path) -> int:
    return shutil.disk_usage(path).free


def group_rss_bytes(pgid: int) -> int:
    output = subprocess.check_output(['ps', '-axo', 'pgid=,rss='], text=True, timeout=5)
    total = 0
    for line in output.splitlines():
        group, rss = line.split()
        if int(group) == pgid:
            total += int(rss) * 1024
    return total


def _signal_group(pid: int, number: int) -> None:
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        pass
    except PermissionError:
        rows = subprocess.check_output(['ps', '-axo', 'pgid=,stat='], text=True, timeout=5)
        if any(
            int(group) == pid and not state.startswith('Z')
            for group, state in (line.split() for line in rows.splitlines())
        ):
            raise


def run_budgeted_child(
    command: Sequence[str],
    cwd: str | Path,
    log_path: str | Path,
    *,
    min_free_disk_gib: float = 30,
    max_rss_gib: float = 6,
    sample_interval: float = 1,
    grace_seconds: float = 5,
    observations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    for value, positive in (
        (min_free_disk_gib, False),
        (max_rss_gib, True),
        (sample_interval, True),
        (grace_seconds, False),
    ):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (positive and value == 0):
            raise ValueError('Resource limits must be finite with positive RSS and sampling interval')
    cwd, log_path = Path(cwd), Path(log_path)
    result = observations if observations is not None else {}
    result.update(
        exit_code=-1,
        peak_rss_bytes=0,
        sampled_peak_rss_bytes=0,
        min_free_disk_bytes=free_disk_bytes(cwd),
        stop_reason=None,
    )
    minimum_free = min_free_disk_gib * 1024**3
    if result['min_free_disk_bytes'] < minimum_free:
        result['stop_reason'] = 'disk_reserve'
        return result
    child: subprocess.Popen[bytes] | None = None
    reaped = False
    usage: Any = None

    def collect(process: subprocess.Popen[bytes], block: bool = False) -> bool:
        nonlocal reaped, usage
        if reaped:
            return True
        pid, status, child_usage = os.wait4(process.pid, 0 if block else os.WNOHANG)
        if pid:
            reaped, usage = True, child_usage
            process.returncode = os.waitstatus_to_exitcode(status)
        return reaped

    def terminate(process: subprocess.Popen[bytes]) -> None:
        _signal_group(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + grace_seconds
        while not collect(process) and time.monotonic() < deadline:
            time.sleep(0.02)
        _signal_group(process.pid, signal.SIGKILL)
        collect(process, block=True)

    try:
        with log_path.open('x') as log:
            child = subprocess.Popen(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            result['worker_pid'] = child.pid
            while not collect(child):
                rss = group_rss_bytes(child.pid)
                result['sampled_peak_rss_bytes'] = max(result['sampled_peak_rss_bytes'], rss)
                free = free_disk_bytes(cwd)
                result['min_free_disk_bytes'] = min(result['min_free_disk_bytes'], free)
                if rss > max_rss_gib * 1024**3:
                    result['stop_reason'] = 'rss_limit'
                elif free < minimum_free:
                    result['stop_reason'] = 'disk_reserve'
                if result['stop_reason']:
                    terminate(child)
                    break
                time.sleep(sample_interval)
    except BaseException as error:
        result['stop_reason'] = 'interrupted' if isinstance(error, (KeyboardInterrupt, SystemExit)) else 'monitor_error'
        if child is not None:
            terminate(child)
        raise
    finally:
        if child is not None:
            _signal_group(child.pid, signal.SIGKILL)
            collect(child, block=True)
            result['exit_code'] = child.returncode
        own_peak = rss_bytes(usage.ru_maxrss) if usage else 0
        result['peak_rss_bytes'] = max(own_peak, result['sampled_peak_rss_bytes'])
    return result
