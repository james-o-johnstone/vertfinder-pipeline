import fcntl
import hashlib
import json
import os
import resource
import shutil
import sys
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from .models import JsonObject


def read_json(path: str | Path) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> JsonObject:
        result: JsonObject = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ValueError(f'Nonfinite JSON value: {value}')

    try:
        return json.loads(Path(path).read_text(), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'Cannot read JSON {path}: {error}') from error


def atomic_json(target: str | Path, value: object) -> None:
    path = Path(target)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.partial')
    try:
        with temporary.open('x') as out:
            json.dump(value, out, indent=2, sort_keys=True, allow_nan=False)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def hash_file(path: str | Path) -> str:
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def json_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def report_digest(report: JsonObject) -> str:
    return json_digest({key: value for key, value in report.items() if key not in ('report_sha256', 'status')})


def validate_output_paths(input_paths: Iterable[str | Path], output_paths: Iterable[str | Path]) -> None:
    inputs = [Path(path) for path in input_paths]
    outputs = [Path(path) for path in output_paths]
    for index, output in enumerate(outputs):
        for other in inputs + outputs[:index]:
            if output.resolve() == other.resolve() or (output.exists() and other.exists() and output.samefile(other)):
                raise ValueError(f'Output aliases an input or another output: {output}')


def check_disk(path: str | Path, min_free_disk_gib: float) -> None:
    free = shutil.disk_usage(path).free
    if free < min_free_disk_gib * 1024**3:
        raise RuntimeError(f'Insufficient free disk: {free / 1024**3:.1f} GiB; reserve {min_free_disk_gib} GiB')


def safe_directory(directory: str | Path, output_root: str | Path) -> Path:
    path, root = Path(directory), Path(output_root)
    if not path.is_relative_to(root):
        raise ValueError(f'Directory escapes output root: {path}')
    current = root
    for component in path.relative_to(root).parts:
        current /= component
        if current.is_symlink():
            raise ValueError(f'Symlink in output path: {current}')
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def exclusive_lock(path: Path, busy_message: str) -> Iterator[TextIO]:
    if path.is_symlink():
        raise ValueError(f'Lock must not be a symlink: {path}')
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(busy_message) from error
        yield lock


def rss_bytes(ru_maxrss: int) -> int:
    """Convert getrusage's ru_maxrss, which is bytes on macOS and KiB on Linux."""
    return int(ru_maxrss * (1 if sys.platform == 'darwin' else 1024))


def peak_rss_bytes(who: int = resource.RUSAGE_SELF) -> int:
    return rss_bytes(resource.getrusage(who).ru_maxrss)
