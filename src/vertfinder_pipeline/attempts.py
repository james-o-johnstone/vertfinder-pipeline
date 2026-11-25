"""Build attempts: the supervising parent runs each worker in a fresh attempt directory, and only a verified
attempt becomes the target of a directory's completed.json pointer."""

import os
import resource
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from . import process
from .files import atomic_json, check_disk, peak_rss_bytes, read_json, safe_directory
from .models import JsonObject
from .regional_artifacts import hash_artifacts, validate_attempt
from .validation import is_finite


@contextmanager
def interrupt_handlers() -> Iterator[None]:
    def interrupt(signum: int, frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f'Interrupted by signal {signum}')

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def new_attempt(directory: Path, output_root: Path) -> Path:
    attempt = safe_directory(directory / 'attempts', output_root) / uuid.uuid4().hex
    attempt.mkdir()
    return attempt


def write_pointer(directory: Path, attempt: Path, fingerprint: str, name: str = 'completed.json') -> None:
    atomic_json(directory / name, {'attempt': str(attempt.relative_to(directory)), 'fingerprint': fingerprint})


def attempt_from_pointer(directory: Path, fingerprint: str, name: str = 'completed.json') -> Path | None:
    pointer = directory / name
    if pointer.is_symlink() or not pointer.is_file():
        return None
    try:
        value = read_json(pointer)
        relative = Path(value['attempt'])
        if (
            value.get('fingerprint') != fingerprint
            or relative.is_absolute()
            or len(relative.parts) != 2
            or relative.parts[0] != 'attempts'
        ):
            return None
        attempt = directory / relative
        if attempt.resolve() != attempt or not attempt.is_dir():
            return None
        return attempt
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return None


def reusable_attempt(directory: Path, fingerprint: str) -> Path | None:
    attempt = attempt_from_pointer(directory, fingerprint)
    if attempt is None:
        return None
    report_path = attempt / 'report.json'
    try:
        if report_path.is_symlink():
            return None
        report = read_json(report_path)
        if report.get('fingerprint') != fingerprint:
            return None
        validate_attempt(attempt, report)
        return attempt
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return None


def run_child(
    command: list[str],
    attempt: Path,
    lock_fd: int,
    *,
    min_free_disk_gib: float = 0,
    max_rss_gib: float = 6,
    observations: dict[str, Any] | None = None,
) -> tuple[int, int]:
    from .build_resources import run_budgeted_child

    result = run_budgeted_child(
        command,
        attempt,
        attempt / 'build.log',
        lock_fd,
        min_free_disk_gib=min_free_disk_gib,
        max_rss_gib=max_rss_gib,
        observations=observations,
    )
    return int(result['exit_code']), int(result['peak_rss_bytes'])


def worker_report(attempt: str | Path) -> JsonObject:
    try:
        report: object = read_json(Path(attempt) / 'report.json')
        if not isinstance(report, dict):
            raise ValueError(f'Expected worker report object, got {type(report).__name__}')
        tools_peak = report.get('tools_peak_rss_bytes', 0)
        if not is_finite(tools_peak) or tools_peak < 0:
            report.update(tools_peak_rss_bytes=0, worker_report_error='Invalid child RSS measurement')
        return report
    except ValueError as error:
        return {'stage': 'starting', 'worker_report_error': str(error)}


def cleanup_scratch(attempt: Path, database: str) -> None:
    for suffix in ('', '-journal', '-wal', '-shm'):
        (attempt / (database + suffix)).unlink(missing_ok=True)
    temporary = attempt / 'tile-tmp'
    if temporary.exists():
        shutil.rmtree(temporary)


def finalize_scratch(attempt: Path, database: str, report: JsonObject) -> None:
    try:
        cleanup_scratch(attempt, database)
        report['scratch_cleaned'] = True
    except OSError as error:
        report.update(scratch_cleaned=False, scratch_cleanup_error=str(error))
        print(f'{attempt}: scratch cleanup deferred: {error}', flush=True)
    atomic_json(attempt / 'report.json', report)


def supervise_attempt(
    command: list[str],
    attempt: Path,
    lock_fd: int,
    limits: Mapping[str, Any],
    *,
    fingerprint: str,
    still_current: Callable[[], bool],
    label: str,
    changed_message: str,
    scratch: str,
) -> None:
    """Run a worker, accept its attempt only if it verifies against unchanged inputs, then point at it."""
    report: JsonObject | None = None
    observations: dict[str, Any] = {}
    try:
        code, rss = run_child(
            command,
            attempt,
            lock_fd,
            min_free_disk_gib=limits['min_free_disk_gib'],
            max_rss_gib=limits['max_rss_gib'],
            observations=observations,
        )
        report = worker_report(attempt)
        report.update(observations, exit_code=code, peak_rss_bytes=max(rss, report.get('tools_peak_rss_bytes', 0)))
        if code or observations.get('stop_reason') or report.get('status') != 'completed':
            raise RuntimeError(
                f'{label} failed at {report.get("stage")} ({observations.get("stop_reason")}); '
                f'see {attempt / "build.log"}'
            )
        if report.get('fingerprint') != fingerprint or not still_current():
            raise RuntimeError(changed_message)
        validate_attempt(attempt, report)
        atomic_json(attempt / 'report.json', report)
        write_pointer(attempt.parent.parent, attempt, fingerprint)
    except BaseException as error:
        if report is None:
            report = worker_report(attempt)
        report.update(observations, status='failed', error=f'{type(error).__name__}: {error}')
        report['peak_rss_bytes'] = max(report.get('peak_rss_bytes', 0), report.get('tools_peak_rss_bytes', 0))
        atomic_json(attempt / 'report.json', report)
        if isinstance(error, KeyboardInterrupt):
            raise
        raise RuntimeError(f'{label} failed: {error}') from error
    finalize_scratch(attempt, scratch, report)


class AttemptRecorder:
    """A worker's report.json, saved before and after every stage so a stopped attempt shows where it stopped."""

    def __init__(self, attempt: Path, report: JsonObject, *, label: str, min_free_disk_gib: float) -> None:
        self.attempt = attempt
        self.report = report
        self.label = label
        self.min_free_disk_gib = min_free_disk_gib
        self.started = time.monotonic()
        report.setdefault('started_at', datetime.now(UTC).isoformat())
        report.setdefault('timings_seconds', {})

    def save(self) -> None:
        self.report.update(
            elapsed_seconds=round(time.monotonic() - self.started, 3),
            worker_peak_rss_bytes=peak_rss_bytes(resource.RUSAGE_SELF),
            tools_peak_rss_bytes=peak_rss_bytes(resource.RUSAGE_CHILDREN),
        )
        atomic_json(self.attempt / 'report.json', self.report)

    def stage[T](self, name: str, operation: Callable[[], T]) -> T:
        self.report['stage'] = name
        print(f'{self.label}: {name}', flush=True)
        self.save()
        check_disk(self.attempt, self.min_free_disk_gib)
        before = time.monotonic()
        result = operation()
        self.report['timings_seconds'][name] = round(time.monotonic() - before, 3)
        self.save()
        return result

    def fail(self, error: BaseException) -> None:
        self.report.update(status='failed', error=f'{type(error).__name__}: {error}')
        self.save()


def tile_command(tippecanoe: str, attempt: Path, geojson: Path) -> list[str]:
    return [
        tippecanoe,
        '-o',
        str(attempt / 'gradients.pmtiles'),
        '-Z10',
        '-z16',
        '--layer=gradients',
        f'--temporary-directory={attempt / "tile-tmp"}',
        str(geojson),
    ]


def complete_attempt(recorder: AttemptRecorder, tippecanoe: str) -> JsonObject:
    """Write tiles from the attempt's climbs.db, then hash and validate every artifact."""
    attempt, report = recorder.attempt, recorder.report
    database, geojson = attempt / 'climbs.db', attempt / 'gradients-ways.geojson'
    report['tile_features'] = recorder.stage('way_geojson', lambda: process.build_way_tiles_geojson(database, geojson))
    artifacts = [database.name, geojson.name]
    if report['hill_count']:
        (attempt / 'tile-tmp').mkdir()
        command = tile_command(tippecanoe, attempt, geojson)
        report['tile_command'] = command
        recorder.stage(
            'pmtiles', lambda: subprocess.run(command, check=True, env={**os.environ, 'TIPPECANOE_MAX_THREADS': '1'})
        )
        report['tile_status'] = 'completed'
        artifacts.append('gradients.pmtiles')
    else:
        report['tile_status'] = 'empty'
    report['artifacts'] = hash_artifacts(attempt, artifacts)
    report['status'] = 'completed'
    report['checks'] = recorder.stage('validation', lambda: validate_attempt(attempt, report))
    report['stage'] = 'completed'
    recorder.save()
    return report
