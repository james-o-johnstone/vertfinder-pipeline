"""Viewfinder Panoramas 1" tiles: ranged downloads from remote zip archives, caching and sampling."""

import io
import math
import tempfile
import threading
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Literal

import rasterio
import requests

from .elevation_sources import CopernicusSampler, TileStore
from .models import Bounds

VIEWFINDER_CACHE_DIR = Path('viewfinder_tiles')
VIEWFINDER_VERSION = 'Viewfinder Panoramas 1 arcsecond'
BASE_URL = 'https://viewfinderpanoramas.org/dem1'
HGT_BYTES = 3601 * 3601 * 2


def tile_path(cache: str | Path, lat: int, lon: int) -> Path:
    north = f'N{lat:02d}' if lat >= 0 else f'S{-lat:02d}'
    east = f'E{lon:03d}' if lon >= 0 else f'W{-lon:03d}'
    return Path(cache) / f'{north}{east}.hgt'


def archive_name(lat: int, lon: int) -> str:
    row = lat // 4 if lat >= 0 else (-lat - 1) // 4
    return f'{"S" if lat < 0 else ""}{chr(ord("A") + row)}{(lon + 180) // 6 + 1:02d}'


def validate_tile(path: Path) -> None:
    if path.stat().st_size != HGT_BYTES:
        raise ValueError(f'Viewfinder requires 1 arcsecond 3601 × 3601 HGT: {path}')
    with rasterio.open(path) as source:
        if source.driver != 'SRTMHGT' or source.shape != (3601, 3601) or source.crs.to_epsg() != 4326:
            raise ValueError(f'Invalid Viewfinder 1 arcsecond raster: {path}')


class RemoteArchive(io.RawIOBase):
    def __init__(self, url: str, size: int, etag: str | None = None) -> None:
        self.url, self.size, self.etag = url, size, etag
        self.position = 0

    def seekable(self) -> Literal[True]:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = 0) -> int:
        position = offset + (self.position if whence == 1 else self.size if whence == 2 else 0)
        if position < 0:
            raise ValueError('Negative ZIP offset')
        self.position = position
        return position

    def read(self, size: int | None = -1) -> bytes:
        size = self.size - self.position if size is None or size < 0 else min(size, self.size - self.position)
        if size <= 0:
            return b''
        end = self.position + size - 1
        headers = {'Range': f'bytes={self.position}-{end}'}
        if self.etag:
            headers['If-Match'] = self.etag
        with requests.get(self.url, headers=headers, stream=True, timeout=(15, 60)) as response:
            response.raise_for_status()
            if (
                response.status_code != 206
                or response.headers.get('Content-Range') != f'bytes {self.position}-{end}/{self.size}'
            ):
                raise ValueError('Viewfinder archive server did not honor the exact HTTP Range')
            etag = response.headers.get('ETag')
            if self.etag is not None and etag is not None and etag != self.etag:
                raise ValueError('Viewfinder archive changed between Range reads')
            if self.etag is None:
                self.etag = etag
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body.extend(chunk)
                if len(body) > size:
                    raise ValueError('Viewfinder archive Range response exceeded requested size')
            if len(body) != size:
                raise ValueError('Truncated Viewfinder archive Range response')
        self.position += size
        return bytes(body)


@lru_cache(maxsize=32)
def _archive(name: str) -> tuple[threading.Lock, zipfile.ZipFile] | None:
    url = f'{BASE_URL}/{name}.zip'
    with requests.head(url, timeout=(15, 30)) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        size = int(response.headers.get('Content-Length', 0))
        if size < 22:
            raise ValueError('Invalid Viewfinder ZIP size')
        # This server uses different validators for HEAD and ranged GET responses.
        reader = RemoteArchive(url, size)
    return threading.Lock(), zipfile.ZipFile(reader)


def download_tile(path: str | Path) -> bool:
    path = Path(path)
    if path.exists():
        validate_tile(path)
        return True
    stem = path.stem
    lat = int(stem[1:3]) * (1 if stem[0] == 'N' else -1)
    lon = int(stem[4:7]) * (1 if stem[3] == 'E' else -1)
    archive = _archive(archive_name(lat, lon))
    if archive is None:
        return False
    lock, source = archive
    with lock:
        entries = [entry for entry in source.infolist() if Path(entry.filename).name.lower() == path.name.lower()]
        if not entries:
            return False
        if len(entries) != 1 or entries[0].file_size != HGT_BYTES:
            raise ValueError(f'Invalid or duplicate Viewfinder 1 arcsecond entry: {path.name}')
        body = source.read(entries[0])
    if len(body) != HGT_BYTES:
        raise ValueError(f'Truncated Viewfinder HGT: {path.name}')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.hgt', delete=False) as output:
            temporary = Path(output.name)
            output.write(body)
        if temporary.stat().st_size != HGT_BYTES:
            raise ValueError('Incomplete Viewfinder cache write')
        temporary.replace(path)
        validate_tile(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


class ViewfinderStore(TileStore):
    source_name = 'Viewfinder'

    def path_for(self, lat: int, lon: int) -> Path:
        return tile_path(self.cache_dir, lat, lon)

    def download(self, path: Path) -> bool:
        return download_tile(path)

    def validate(self, path: Path) -> None:
        validate_tile(path)


class ViewfinderSampler(CopernicusSampler):
    def __init__(self, cache_dir: str | Path = VIEWFINDER_CACHE_DIR, *, cache_bytes: int = 128 * 1024**2) -> None:
        self.store = ViewfinderStore(cache_dir, cache_bytes=cache_bytes)


def download_viewfinder_tiles(bounds: Bounds, cache_dir: str | Path = VIEWFINDER_CACHE_DIR) -> list[Path]:
    west, south, east, north = bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError('Invalid geographic elevation bounds')
    paths = []
    for lat in range(math.floor(south), math.ceil(north)):
        for lon in range(math.floor(west), math.ceil(east)):
            path = tile_path(cache_dir, lat, lon)
            if download_tile(path):
                paths.append(path)
    return paths
