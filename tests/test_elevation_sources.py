import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import rasterio
import requests
from rasterio.transform import from_origin

from vertfinder_pipeline import elevation_sources as sources


def write_tile(cache, lat=51, lon=-3, values=((0, 10), (20, 30)), transform=None, nodata=None):
    lat_name = f'N{lat:02d}' if lat >= 0 else f'S{-lat:02d}'
    lon_name = f'E{lon:03d}' if lon >= 0 else f'W{-lon:03d}'
    path = cache / f'Copernicus_DSM_COG_10_{lat_name}_00_{lon_name}_00_DEM.tif'
    band = np.asarray(values, dtype=np.float32)
    with rasterio.open(
        path,
        'w',
        driver='GTiff',
        width=band.shape[1],
        height=band.shape[0],
        count=1,
        dtype='float32',
        crs='EPSG:4326',
        nodata=nodata,
        transform=transform or from_origin(lon, lat + 1, 0.5, 0.5),
    ) as dst:
        dst.write(band, 1)
    return path


def response(content=b'', status=200, content_type='image/tiff', length=None):
    result: Any = requests.Response()
    result.status_code = status
    result._content = content
    result._content_consumed = True
    result.headers = {'Content-Type': content_type, 'Content-Length': str(len(content) if length is None else length)}
    result.iter_content = lambda chunk_size: iter([content])
    return result


class CopernicusSamplingTest(unittest.TestCase):
    def test_decoded_cache_evicts_least_recently_used_by_bytes(self):
        first = write_tile(self.cache, lat=50)
        second = write_tile(self.cache, lat=51)
        third = write_tile(self.cache, lat=52)
        store = sources._TileStore(self.cache, cache_bytes=32)
        store.band_for(first)
        store.band_for(second)
        store.band_for(first)
        first.unlink()
        second.unlink()
        store.band_for(third)
        np.testing.assert_array_equal(store.band_for(first), [[0, 10], [20, 30]])
        with self.assertRaises(rasterio.errors.RasterioIOError):
            store.band_for(second)
        self.assertLessEqual(sum(band.nbytes for band in store.bands.values()), 32)

    def test_tile_larger_than_budget_is_sampled_without_retention(self):
        path = write_tile(self.cache)
        store = sources._TileStore(self.cache, cache_bytes=8)
        np.testing.assert_array_equal(store.band_for(path), [[0, 10], [20, 30]])
        path.unlink()
        with self.assertRaises(rasterio.errors.RasterioIOError):
            store.band_for(path)

    def test_cache_budget_does_not_change_float32_samples(self):
        write_tile(self.cache)
        expected = self.sample([51.5, 51.75], [-2.5, -2.75])
        for budget in (0, 8, 32, 2 * 1024**3):
            sampler = sources.CopernicusSampler(self.cache, cache_bytes=budget)
            np.testing.assert_array_equal(sampler.sample([51.5, 51.75], [-2.5, -2.75]), expected)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)

    def sample(self, lat, lon):
        return sources.lookup_copernicus_elevations(np.array(lat), np.array(lon), self.cache)

    def test_bilinear_midpoint_and_zero_pixel(self):
        write_tile(self.cache)
        with patch(
            'vertfinder_pipeline.elevation_sources.requests.get', side_effect=AssertionError('cached sample used HTTP')
        ):
            heights = self.sample([51.5, 51.75], [-2.5, -2.75])
        np.testing.assert_array_equal(heights, [15.0, 0.0])
        self.assertEqual(heights.dtype, np.float32)

    def test_nodata_is_not_averaged_and_zero_weight_nodata_is_ignored(self):
        write_tile(self.cache, values=((0, -9999), (20, 30)), nodata=-9999)
        heights = self.sample([51.75, 51.75, 51.5], [-2.75, -2.25, -2.5])
        self.assertEqual(heights[0], 0)
        self.assertTrue(np.isnan(heights[1:]).all())

    def test_provider_shift_selects_real_footprints_at_degree_seams(self):
        write_tile(self.cache, lat=50, values=((7, 8), (9, 10)), transform=from_origin(-3.25, 51.25, 0.5, 0.5))
        write_tile(self.cache, lon=-2, values=((40, 50), (60, 70)), transform=from_origin(-2.25, 52.25, 0.5, 0.5))
        write_tile(self.cache, values=((70, 70), (70, 70)), transform=from_origin(-3.25, 52.25, 0.5, 0.5))
        with patch(
            'vertfinder_pipeline.elevation_sources.requests.get', side_effect=AssertionError('cached seam used HTTP')
        ):
            heights = self.sample([51.0, 51.5], [-3.0, -2.1])
        np.testing.assert_allclose(heights, [7, 62], atol=1e-5)

    def test_longitude_resolution_changes_at_50_and_60_degrees(self):
        for lat in (49, 50, 59, 60):
            dx = 0.25 if lat in (49, 59) else 0.5
            write_tile(self.cache, lat=lat, values=((0, 10), (20, 30)), transform=from_origin(-3, lat + 0.8, dx, 0.2))
            self.assertAlmostEqual(self.sample([lat + 0.6], [-3 + dx])[0], 15)

    def test_boundary_kernel_uses_cached_neighbor_pixels(self):
        write_tile(self.cache, transform=from_origin(-3.25, 52.25, 0.5, 0.5))
        write_tile(self.cache, lon=-2, values=((40, 50), (60, 70)), transform=from_origin(-2.25, 52.25, 0.5, 0.5))
        with patch(
            'vertfinder_pipeline.elevation_sources.requests.get',
            side_effect=AssertionError('cached neighbor used HTTP'),
        ):
            self.assertAlmostEqual(self.sample([51.75], [-2.3])[0], 32)

    def test_outer_edge_uses_logged_nearest_fallback_only_inside_footprint(self):
        write_tile(self.cache)
        with patch('vertfinder_pipeline.elevation_sources.requests.get', return_value=response(status=404)):
            with self.assertLogs('vertfinder_pipeline.elevation_sources', level='WARNING') as logs:
                self.assertEqual(self.sample([51.9], [-2.9])[0], 0)
            self.assertIn('nearest', '\n'.join(logs.output))
            with self.assertRaisesRegex(sources.ElevationCoverageError, 'coverage'):
                self.sample([53], [-2.5])

    def test_missing_tile_raises_coverage_error_not_zero_height(self):
        with patch('vertfinder_pipeline.elevation_sources.requests.get', return_value=response(status=404)):
            with self.assertRaisesRegex(sources.ElevationCoverageError, 'coverage'):
                self.sample([51.5], [-2.5])

    def test_empty_input_preserves_array_contract(self):
        heights = self.sample([], [])
        self.assertEqual(heights.shape, (0,))
        self.assertEqual(heights.dtype, np.float32)


class CopernicusDownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / 'cache'
        self.cache.mkdir()
        self.fixture = write_tile(Path(self.tmp.name)).read_bytes()

    def test_valid_download_is_atomic_and_reused(self):
        def get(url, **kwargs):
            self.assertEqual(
                url,
                'https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_N51_00_W003_00_DEM/Copernicus_DSM_COG_10_N51_00_W003_00_DEM.tif',
            )
            self.assertFalse(list(self.cache.glob('*.tif')))
            return response(self.fixture)

        with patch('vertfinder_pipeline.elevation_sources.requests.get', side_effect=get) as http:
            sources.download_copernicus_tiles((-2.9, 51.1, -2.1, 51.9), self.cache)
            sources.download_copernicus_tiles((-2.9, 51.1, -2.1, 51.9), self.cache)
        self.assertEqual(http.call_count, 1)
        self.assertEqual(len(list(self.cache.glob('*.tif'))), 1)
        self.assertEqual(len(list(self.cache.iterdir())), 1)
        with rasterio.open(next(self.cache.glob('*.tif'))) as src:
            np.testing.assert_array_equal(src.read(1), [[0, 10], [20, 30]])

    def test_integer_bounds_prefetch_shifted_footprints_and_boundary_kernel(self):
        fixtures = {}
        for lat in (50, 51):
            for lon in (-3, -2):
                path = write_tile(
                    Path(self.tmp.name), lat=lat, lon=lon, transform=from_origin(lon - 0.25, lat + 1.25, 0.5, 0.5)
                )
                fixtures[path.name] = path.read_bytes()

        def get(url, **kwargs):
            return response(fixtures[url.rsplit('/', 1)[-1]])

        with patch('vertfinder_pipeline.elevation_sources.requests.get', side_effect=get):
            sources.download_copernicus_tiles((-3, 51, -2, 52), self.cache)
        self.assertEqual({path.name for path in self.cache.glob('*.tif')}, set(fixtures))
        with patch(
            'vertfinder_pipeline.elevation_sources.requests.get',
            side_effect=AssertionError('prefetch missed boundary tile'),
        ):
            heights = sources.lookup_copernicus_elevations([51.0, 51.75], [-2.5, -2.1], self.cache)
        np.testing.assert_allclose(heights, [10, 12], atol=1e-5)

    def test_invalid_downloads_never_become_cache_entries(self):
        for reply in (
            response(b'<html>error</html>', content_type='text/html'),
            response(b'not a TIFF'),
            response(self.fixture, length=len(self.fixture) + 1),
            response(self.fixture[:100]),
        ):
            with self.subTest(length=reply.headers['Content-Length']):
                with patch('vertfinder_pipeline.elevation_sources.requests.get', return_value=reply) as http:
                    with self.assertRaises((sources.ElevationCoverageError, RuntimeError)):
                        sources.download_copernicus_tiles((-2.9, 51.1, -2.1, 51.9), self.cache)
                self.assertLessEqual(http.call_count, 3)
                self.assertEqual(list(self.cache.iterdir()), [])

    def test_missing_bbox_tiles_are_reported_explicitly(self):
        with patch('vertfinder_pipeline.elevation_sources.requests.get', return_value=response(status=404)):
            with self.assertLogs('vertfinder_pipeline.elevation_sources', level='WARNING') as logs:
                sources.download_copernicus_tiles((-2.9, 51.1, -2.1, 51.9), self.cache)
        self.assertIn('unavailable', '\n'.join(logs.output))
        self.assertEqual(list(self.cache.iterdir()), [])
