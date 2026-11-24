"""Copernicus GLO-30 tile download, validation, caching and bilinear sampling at OSM nodes."""

import hashlib
import logging
import math
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
import requests

from .models import BoolArray, Bounds, Float32Array, Float64Array, Floats, IntArray

type TileMetadata = tuple[Any, Any, int, int]

COPERNICUS_BASE_URL = 'https://copernicus-dem-30m.s3.amazonaws.com'
COPERNICUS_CACHE_DIR = Path('copernicus_tiles')
COPERNICUS_VERSION = 'AWS GLO-30 2021 distribution'
_LATITUDE_PIXEL_DEG = 1 / 3600
_MAX_LONGITUDE_PIXEL_DEG = 10 / 3600
logger = logging.getLogger(__name__)


class ElevationCoverageError(RuntimeError):
    pass


def copernicus_tile_path(cache_dir: str | Path, lat: int, lon: int) -> Path:
    lat_name = f'N{lat:02d}' if lat >= 0 else f'S{-lat:02d}'
    lon_name = f'E{lon:03d}' if lon >= 0 else f'W{-lon:03d}'
    return Path(cache_dir) / f'Copernicus_DSM_COG_10_{lat_name}_00_{lon_name}_00_DEM.tif'


def _validate_tile(path: Path) -> None:
    with rasterio.open(path) as src:
        t = src.transform
        if (
            src.driver != 'GTiff'
            or src.count != 1
            or src.crs != rasterio.crs.CRS.from_epsg(4326)
            or t.a <= 0
            or t.e >= 0
            or t.b != 0
            or t.d != 0
            or not np.isfinite(tuple(t)).all()
        ):
            raise ValueError(f'Invalid Copernicus raster: {path}')
        for _, window in src.block_windows(1):
            src.read(1, window=window, masked=True)


def _download_tile(path: Path) -> bool:
    if path.exists():
        _validate_tile(path)
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f'{COPERNICUS_BASE_URL}/{path.stem}/{path.name}'
    for attempt in range(3):
        tmp = None
        try:
            with requests.get(url, stream=True, timeout=(10, 60)) as reply:
                if reply.status_code == 404:
                    return False
                reply.raise_for_status()
                if 'html' in reply.headers.get('Content-Type', '').lower():
                    raise ValueError('Tile download returned HTML')
                expected = int(reply.headers.get('Content-Length', 0))
                with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.part', delete=False) as out:
                    tmp = Path(out.name)
                    received = 0
                    for chunk in reply.iter_content(chunk_size=1 << 20):
                        out.write(chunk)
                        received += len(chunk)
                if received == 0 or (expected and received != expected):
                    raise ValueError(f'Incomplete tile download: {received} / {expected} bytes')
                _validate_tile(tmp)
                tmp.replace(path)
                return True
        except (requests.RequestException, ValueError, rasterio.errors.RasterioError) as exc:
            if attempt == 2:
                raise RuntimeError(f'Failed to acquire {COPERNICUS_VERSION} tile {path.name}: {exc}') from exc
            time.sleep(0.25 * 2**attempt)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    raise AssertionError('unreachable')


def download_copernicus_tiles(bounds: Bounds, cache_dir: str | Path = COPERNICUS_CACHE_DIR) -> list[Path]:
    west, south, east, north = bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError('Invalid geographic elevation bounds')
    print(f'[elev] Copernicus {COPERNICUS_VERSION}; cache: {cache_dir}')
    downloaded = []
    # GLO-30 centres start at (west, north), so edge kernels can need southern/eastern cells.
    for lat in range(max(-90, math.floor(south - _LATITUDE_PIXEL_DEG)), math.ceil(north)):
        for lon in range(math.floor(west), min(180, math.ceil(east + _MAX_LONGITUDE_PIXEL_DEG))):
            path = copernicus_tile_path(cache_dir, lat, lon)
            if _download_tile(path):
                downloaded.append(path)
            else:
                logger.warning('Copernicus tile unavailable: %s; point coverage must be checked at lookup', path.name)
    print(f'    {len(downloaded)} available tiles cached; no mosaic created')
    return downloaded


class TileStore:
    source_name = 'Copernicus'

    def __init__(self, cache_dir: str | Path, *, cache_bytes: int = 128 * 1024**2) -> None:
        if type(cache_bytes) is not int or cache_bytes < 0:
            raise ValueError('Terrain cache budget must be a nonnegative integer')
        self.cache_dir = Path(cache_dir)
        self.cache_bytes = cache_bytes
        self.band_bytes = 0
        self.metadata: dict[Path, TileMetadata] = {}
        self.unavailable: set[Path] = set()
        self.bands: OrderedDict[Path, Float32Array] = OrderedDict()
        self.fallbacks = 0
        self.used_tiles: dict[str, str] = {}

    def path_for(self, lat: int, lon: int) -> Path:
        return copernicus_tile_path(self.cache_dir, lat, lon)

    def download(self, path: Path) -> bool:
        return _download_tile(path)

    def validate(self, path: Path) -> None:
        _validate_tile(path)

    def metadata_for(self, path: Path, download: bool = False) -> TileMetadata | None:
        if path in self.unavailable:
            return None
        if path not in self.metadata:
            if not path.exists():
                if not download:
                    return None
                if not self.download(path):
                    self.unavailable.add(path)
                    return None
            else:
                self.validate(path)
            with rasterio.open(path) as src:
                self.metadata[path] = (src.transform, src.bounds, src.height, src.width)
        return self.metadata[path]

    def band_for(self, path: Path) -> Float32Array:
        if path not in self.bands:
            with rasterio.open(path) as src:
                with path.open('rb') as source:
                    digest = hashlib.file_digest(source, 'sha256').hexdigest()
                if path.name in self.used_tiles and self.used_tiles[path.name] != digest:
                    raise ValueError(f'Previously sampled elevation tile changed: {path}')
                self.used_tiles[path.name] = digest
                expected_bytes = src.width * src.height * np.dtype(np.float32).itemsize
                while self.bands and self.band_bytes + expected_bytes > self.cache_bytes:
                    _, previous = self.bands.popitem(last=False)
                    self.band_bytes -= previous.nbytes
                band: Float32Array = src.read(1, masked=True).astype(np.float32, copy=False).filled(np.nan)
            if band.nbytes > self.cache_bytes:
                return band
            self.bands[path] = band
            self.band_bytes += band.nbytes
        self.bands.move_to_end(path)
        return self.bands[path]

    def resolve(
        self, latitudes: Float64Array, longitudes: Float64Array
    ) -> tuple[list[tuple[Path, IntArray]], BoolArray]:
        groups: list[tuple[Path, IntArray]] = []
        unresolved = np.ones(len(latitudes), dtype=bool)
        nominal, inverse = np.unique(
            np.column_stack((np.floor(latitudes), np.floor(longitudes))), axis=0, return_inverse=True
        )
        for group, (lat, lon) in enumerate(nominal.astype(int)):
            indices = np.flatnonzero(inverse == group)
            candidates = [
                self.path_for(lat + dy, lon + dx)
                for dy in (0, -1, 1)
                for dx in (0, 1, -1)
                if -90 <= lat + dy < 90 and -180 <= lon + dx < 180
            ]
            # Search cached real footprints first: provider pixel centres lie on degree seams.
            for download in (False, True):
                for path in candidates:
                    remaining = indices[unresolved[indices]]
                    if not len(remaining):
                        break
                    metadata = self.metadata_for(path, download=download)
                    if metadata is None:
                        continue
                    _, bounds, _, _ = metadata
                    ys, xs = latitudes[remaining], longitudes[remaining]
                    covered = (bounds.left <= xs) & (xs < bounds.right) & (bounds.bottom < ys) & (ys <= bounds.top)
                    chosen = remaining[covered]
                    if len(chosen):
                        groups.append((path, chosen))
                        unresolved[chosen] = False
        return groups, unresolved

    def local_sample(
        self, path: Path, latitudes: Float64Array, longitudes: Float64Array
    ) -> tuple[Float64Array, BoolArray, Float64Array, Float64Array]:
        transform, _, height, width = self.metadata[path]
        cols: Float64Array
        rows: Float64Array
        cols, rows = (~transform) @ (longitudes, latitudes)
        cols, rows = cols - 0.5, rows - 0.5
        cols = np.where(np.abs(cols - np.rint(cols)) < 1e-8, np.rint(cols), cols)
        rows = np.where(np.abs(rows - np.rint(rows)) < 1e-8, np.rint(rows), rows)
        r0, c0 = np.floor(rows).astype(int), np.floor(cols).astype(int)
        fy, fx = rows - r0, cols - c0
        total = np.zeros(len(rows), dtype=np.float64)
        incomplete = np.zeros(len(rows), dtype=bool)
        band = self.band_for(path)
        for dr, dc, weight in (
            (0, 0, (1 - fy) * (1 - fx)),
            (0, 1, (1 - fy) * fx),
            (1, 0, fy * (1 - fx)),
            (1, 1, fy * fx),
        ):
            rr, cc = r0 + dr, c0 + dc
            active = weight > 0
            inside = active & (rr >= 0) & (rr < height) & (cc >= 0) & (cc < width)
            total[inside] += band[rr[inside], cc[inside]] * weight[inside]
            incomplete |= active & ~inside
        return total, incomplete, rows, cols

    def sample(self, path: Path, latitudes: Float64Array, longitudes: Float64Array) -> Float64Array:
        total, incomplete, rows, cols = self.local_sample(path, latitudes, longitudes)
        if not incomplete.any():
            return total
        transform, _, height, width = self.metadata[path]
        r0, c0 = np.floor(rows).astype(int), np.floor(cols).astype(int)
        fy, fx = rows - r0, cols - c0
        missing = np.zeros(len(rows), dtype=bool)
        for dr, dc, weight in (
            (0, 0, (1 - fy) * (1 - fx)),
            (0, 1, (1 - fy) * fx),
            (1, 0, fy * (1 - fx)),
            (1, 1, fy * fx),
        ):
            rr, cc = r0 + dr, c0 + dc
            edge = (weight > 0) & ((rr < 0) | (rr >= height) | (cc < 0) | (cc >= width))
            indices = np.flatnonzero(edge)
            if not len(indices):
                continue
            xs, ys = transform @ (cc[indices] + 0.5, rr[indices] + 0.5)
            neighbors, uncovered = self.resolve(ys, xs)
            missing[indices[uncovered]] = True
            for neighbor, selection in neighbors:
                values, boundary, nr, nc = self.local_sample(neighbor, ys[selection], xs[selection])
                if boundary.any():
                    band = self.band_for(neighbor)
                    values[boundary] = band[
                        np.floor(nr[boundary] + 0.5).astype(int), np.floor(nc[boundary] + 0.5).astype(int)
                    ]
                    self.fallbacks += int(boundary.sum())
                target = indices[selection]
                total[target] += values * weight[target]
        if missing.any():
            band = self.band_for(path)
            # Coordinates are already footprint-checked; rounding selects their containing pixel.
            total[missing] = band[np.floor(rows[missing] + 0.5).astype(int), np.floor(cols[missing] + 0.5).astype(int)]
            self.fallbacks += int(missing.sum())
        return total


def sample_tiles(node_lat: Floats, node_lon: Floats, store: TileStore) -> Float32Array:
    latitudes = np.asarray(node_lat, dtype=np.float64)
    longitudes = np.asarray(node_lon, dtype=np.float64)
    if (
        latitudes.ndim != 1
        or longitudes.shape != latitudes.shape
        or not np.isfinite(latitudes).all()
        or not np.isfinite(longitudes).all()
        or (np.abs(latitudes) > 90).any()
        or (np.abs(longitudes) > 180).any()
    ):
        raise ValueError('Elevation coordinates must be matching finite geographic arrays')
    groups, uncovered = store.resolve(latitudes, longitudes)
    if uncovered.any():
        first = np.flatnonzero(uncovered)[0]
        raise ElevationCoverageError(
            f'{store.source_name} coverage unavailable for {int(uncovered.sum())} nodes; '
            f'first at ({latitudes[first]}, {longitudes[first]})'
        )
    heights = np.full(len(latitudes), np.nan, dtype=np.float32)
    for path, indices in groups:
        heights[indices] = store.sample(path, latitudes[indices], longitudes[indices])
    return heights


class CopernicusSampler:
    def __init__(self, cache_dir: str | Path = COPERNICUS_CACHE_DIR, *, cache_bytes: int = 128 * 1024**2) -> None:
        self.store = TileStore(cache_dir, cache_bytes=cache_bytes)

    def sample(self, latitudes: Floats, longitudes: Floats) -> Float32Array:
        previous = self.store.fallbacks
        with rasterio.Env(GDAL_CACHEMAX=64 * 1024**2):
            heights = sample_tiles(latitudes, longitudes, self.store)
        if self.store.fallbacks != previous:
            logger.warning(
                '%s boundary nearest-sample fallback: %s samples',
                self.store.source_name,
                self.store.fallbacks - previous,
            )
        self.store.metadata = dict(list(self.store.metadata.items())[-512:])
        self.store.unavailable = set(sorted(self.store.unavailable)[-512:])
        return heights


def lookup_copernicus_elevations(
    node_lat: Floats, node_lon: Floats, cache_dir: str | Path = COPERNICUS_CACHE_DIR
) -> Float32Array:
    print(f'[elev] Copernicus {COPERNICUS_VERSION}; bilinear sampling; cache: {cache_dir}')
    heights = CopernicusSampler(cache_dir).sample(node_lat, node_lon)
    valid = int(np.isfinite(heights).sum())
    print(
        f'    {valid:,} / {len(heights):,} nodes have valid elevation '
        f'({100 * valid / len(heights) if len(heights) else 0:.1f}%)'
    )
    return heights


def make_sampler(source: str, cache_dir: str | Path, *, cache_bytes: int = 128 * 1024**2) -> CopernicusSampler:
    if source == 'copernicus':
        return CopernicusSampler(cache_dir, cache_bytes=cache_bytes)
    if source == 'viewfinder':
        from .viewfinder import ViewfinderSampler

        return ViewfinderSampler(cache_dir, cache_bytes=cache_bytes)
    raise ValueError(f'Unsupported tiled elevation source: {source}')


def default_cache(source: str) -> Path:
    return Path('viewfinder_tiles') if source == 'viewfinder' else COPERNICUS_CACHE_DIR
