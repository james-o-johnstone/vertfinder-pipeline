import fcntl
import hashlib
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import osmium
import requests

from .models import JsonObject
from .regional_build import _fields, _finite, atomic_json, read_json


def osm_timestamp(path: str | Path) -> str:
    with osmium.io.Reader(
        osmium.io.File(str(path), 'pbf'), osmium.osm.NOTHING, thread_pool=osmium.io.ThreadPool(2)
    ) as reader:
        header = reader.header()
        if header.has_multiple_object_versions:
            raise ValueError('History inputs are not supported')
        timestamp = header.get('osmosis_replication_timestamp')
    if not timestamp:
        raise ValueError('OSM header has no replication timestamp')
    return timestamp


def _source(source: Any) -> None:
    _fields(source, {'id', 'url', 'bytes', 'md5'}, set(), 'acquisition source')
    if not isinstance(source['id'], str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', source['id']):
        raise ValueError('Invalid source id')
    if type(source['bytes']) is not int or source['bytes'] <= 0:
        raise ValueError('Source bytes must be a positive integer')
    if not isinstance(source['md5'], str) or not re.fullmatch(r'[0-9a-f]{32}', source['md5']):
        raise ValueError('Source MD5 must be lowercase hexadecimal')
    if not isinstance(source['url'], str):
        raise ValueError('Source URL must be text')
    url = urlparse(source['url'])
    if (
        (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('127.0.0.1', 'localhost')))
        or not re.search(r'-\d{6}\.osm\.pbf$', url.path)
        or url.query
        or url.fragment
        or url.username
    ):
        raise ValueError('An immutable dated HTTPS PBF URL is required')


def _disk(path: Path, remaining: int, reserve: float) -> None:
    if shutil.disk_usage(path).free < remaining + reserve * 1024**3:
        raise ValueError('Insufficient free disk for download and reserve')


def _verify(path: Path, source: JsonObject, expected_timestamp: str) -> JsonObject:
    if path.stat().st_size != source['bytes']:
        raise ValueError('Input length differs from pinned bytes')
    md5, sha256 = hashlib.md5(), hashlib.sha256()
    with path.open('rb') as data:
        for chunk in iter(lambda: data.read(1024 * 1024), b''):
            md5.update(chunk)
            sha256.update(chunk)
    if md5.hexdigest() != source['md5']:
        raise ValueError('Input MD5 differs from pinned checksum')
    timestamp = osm_timestamp(path)
    if timestamp != expected_timestamp:
        raise ValueError(f'OSM timestamp mismatch: {timestamp} != {expected_timestamp}')
    return {'md5': md5.hexdigest(), 'sha256': sha256.hexdigest(), 'osm_timestamp': timestamp}


def acquire_source(
    source: JsonObject,
    output_root: str | Path,
    expected_timestamp: object,
    min_free_disk_gib: float = 30,
    session: requests.Session | None = None,
) -> JsonObject:
    _source(source)
    if not isinstance(expected_timestamp, str) or not re.fullmatch(
        r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', expected_timestamp
    ):
        raise ValueError('Expected timestamp must be UTC ISO 8601')
    if not _finite(min_free_disk_gib) or min_free_disk_gib < 0:
        raise ValueError('Disk reserve must be finite and nonnegative')
    root = Path(output_root).absolute()
    if root.is_symlink():
        raise ValueError('Output root must not be a symlink')
    root.mkdir(parents=True, exist_ok=True)
    output = root / f'{source["id"]}.osm.pbf'
    partial = root / f'{source["id"]}.osm.pbf.partial'
    report_path = root / f'{source["id"]}.report.json'
    lock_path = root / '.acquisition.lock'
    for path in (output, partial, report_path, lock_path):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError(f'Acquisition output must be a regular unaliased file: {path}')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another acquisition is active') from error
        started = time.monotonic()
        reused = output.exists()
        if reused:
            verified = _verify(output, source, expected_timestamp)
        else:
            if partial.exists() and partial.stat().st_size > source['bytes']:
                raise ValueError('Partial file exceeds pinned input length')
            owned_session = session is None
            client = session if session is not None else requests.Session()
            try:
                for attempt in range(3):
                    start = partial.stat().st_size if partial.exists() else 0
                    if start == source['bytes']:
                        break
                    _disk(root, source['bytes'] - start, min_free_disk_gib)
                    headers = {'Accept-Encoding': 'identity'}
                    if start:
                        headers['Range'] = f'bytes={start}-'
                    try:
                        with client.get(source['url'], headers=headers, stream=True, timeout=(15, 90)) as response:
                            response.raise_for_status()
                            if response.status_code == 206:
                                expected = f'bytes {start}-{source["bytes"] - 1}/{source["bytes"]}'
                                if response.headers.get('Content-Range') != expected:
                                    raise ValueError('Invalid Content-Range for pinned input')
                            elif response.status_code == 200:
                                start = 0
                                _disk(root, source['bytes'], min_free_disk_gib)
                            else:
                                raise ValueError('Unexpected download response status')
                            if response.headers.get('Content-Encoding', 'identity') != 'identity':
                                raise ValueError('Encoded download cannot satisfy byte-range contract')
                            length = response.headers.get('Content-Length')
                            if length is not None and int(length) != source['bytes'] - start:
                                raise ValueError('HTTP length differs from pinned input')
                            written = start
                            with partial.open('ab' if start else 'wb') as data:
                                for chunk in response.iter_content(chunk_size=64 * 1024):
                                    if not chunk:
                                        continue
                                    if written + len(chunk) > source['bytes']:
                                        raise ValueError('Download exceeds pinned input length')
                                    _disk(root, len(chunk), min_free_disk_gib)
                                    data.write(chunk)
                                    written += len(chunk)
                        if written == source['bytes']:
                            break
                    except requests.RequestException:
                        if attempt == 2:
                            raise
                        time.sleep(attempt + 1)
                verified = _verify(partial, source, expected_timestamp)
            finally:
                if owned_session:
                    client.close()
            partial.replace(output)
        report = {
            'status': 'completed',
            'source': source,
            'path': str(output),
            **verified,
            'bytes': output.stat().st_size,
            'elapsed_seconds': round(time.monotonic() - started, 3),
        }
        atomic_json(report_path, report)
        return {**report, 'status': 'reused' if reused else 'completed'}


def acquire_manifest(path: str | Path) -> list[JsonObject]:
    path = Path(path).resolve()
    config = read_json(path)
    _fields(
        config,
        {'version', 'output_root', 'expected_timestamp', 'sources'},
        {'min_free_disk_gib'},
        'acquisition manifest',
    )
    if type(config['version']) is not int or config['version'] != 1:
        raise ValueError('Acquisition manifest version must be 1')
    sources = config['sources']
    if not isinstance(sources, list) or not sources:
        raise ValueError('Acquisition sources must be nonempty')
    for source in sources:
        _source(source)
    if len({source['id'] for source in sources}) != len(sources):
        raise ValueError('Duplicate acquisition source id')
    output = (path.parent / config['output_root']).resolve()
    if path.is_relative_to(output):
        raise ValueError('Acquisition manifest must be outside output root')
    reports: list[JsonObject] = []
    for source in sources:
        print(f'acquire: {source["id"]} ({source["bytes"]:,} bytes)', flush=True)
        report = acquire_source(source, output, config['expected_timestamp'], config.get('min_free_disk_gib', 30))
        reports.append(report)
        print(f'acquire: {source["id"]} {report["status"]} {report["elapsed_seconds"]}s', flush=True)
    return reports
