import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import requests

from vertfinder_pipeline import process


def hgt_bytes():
    values = np.zeros((3601, 3601), dtype='>i2')
    values[1800:1802, 1800:1802] = [[0, 10], [20, 30]]
    return values.tobytes()


class ViewfinderTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache = Path(self.temporary.name)

    def test_cached_hgt_bilinear_sampling_preserves_metres_and_zero(self):
        (self.cache / 'N51W003.hgt').write_bytes(hgt_bytes())
        with patch('requests.get', side_effect=AssertionError('cached HGT must not use HTTP')):
            heights = process.lookup_elevations(
                [51.5, 51.5 - 1 / 7200], [-2.5, -2.5 + 1 / 7200], source='viewfinder', cache_dir=self.cache
            )
        np.testing.assert_allclose(heights, [0, 15], atol=1e-4)
        self.assertEqual(heights.dtype, np.float32)

    def test_wrong_resolution_is_rejected(self):
        (self.cache / 'N51W003.hgt').write_bytes(np.zeros((1201, 1201), dtype='>i2').tobytes())
        with self.assertRaisesRegex(ValueError, '1.arcsecond|3601'):
            process.lookup_elevations([51.5], [-2.5], source='viewfinder', cache_dir=self.cache)

    def test_hgt_nodata_is_masked_but_zero_weight_nodata_is_ignored(self):
        values = np.frombuffer(hgt_bytes(), dtype='>i2').copy().reshape(3601, 3601)
        values[1800, 1801] = -32768
        (self.cache / 'N51W003.hgt').write_bytes(values.tobytes())
        heights = process.lookup_elevations(
            [51.5, 51.5 - 1 / 7200], [-2.5, -2.5 + 1 / 7200], source='viewfinder', cache_dir=self.cache
        )
        self.assertEqual(heights[0], 0)
        self.assertTrue(np.isnan(heights[1]))

    def test_unavailable_one_arcsecond_data_has_no_lower_resolution_fallback(self):
        from tests.test_elevation_sources import response
        from vertfinder_pipeline import viewfinder
        from vertfinder_pipeline.elevation_sources import ElevationCoverageError

        viewfinder._archive.cache_clear()
        self.addCleanup(viewfinder._archive.cache_clear)
        with (
            patch('vertfinder_pipeline.viewfinder.requests.head', return_value=response(status=404)) as head,
            patch('vertfinder_pipeline.viewfinder.requests.get', side_effect=AssertionError('unexpected fallback')),
        ):
            with self.assertRaisesRegex(ElevationCoverageError, 'Viewfinder coverage'):
                process.lookup_elevations([51.5], [-2.5], source='viewfinder', cache_dir=self.cache)
        self.assertTrue(all('/dem1/' in call.args[0] for call in head.call_args_list))

    def test_only_required_archive_member_is_read_using_exact_ranges(self):
        from vertfinder_pipeline import viewfinder

        viewfinder._archive.cache_clear()
        self.addCleanup(viewfinder._archive.cache_clear)
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('M30/N51W003.hgt', hgt_bytes())
            archive.writestr('unused.txt', 'unrelated')
        body = data.getvalue()

        def head(url, **kwargs):
            response: Any = requests.Response()
            response.status_code = 200
            response.headers = {'Content-Length': str(len(body)), 'ETag': 'head-format'}
            response._content = b''
            response._content_consumed = True
            return response

        def get(url, headers, **kwargs):
            if 'If-Match' in headers and headers['If-Match'] != 'get-format':
                response: Any = requests.Response()
                response.status_code = 412
                response._content = b''
                response._content_consumed = True
                return response
            first, last = map(int, headers['Range'].removeprefix('bytes=').split('-'))
            response = requests.Response()
            response.status_code = 206
            response.headers = {'Content-Range': f'bytes {first}-{last}/{len(body)}', 'ETag': 'get-format'}
            response._content = body[first : last + 1]
            response._content_consumed = True
            return response

        with (
            patch('vertfinder_pipeline.viewfinder.requests.head', head),
            patch('vertfinder_pipeline.viewfinder.requests.get', get),
        ):
            self.assertTrue(viewfinder.download_tile(self.cache / 'N51W003.hgt'))
        self.assertEqual((self.cache / 'N51W003.hgt').read_bytes(), hgt_bytes())
        self.assertFalse((self.cache / 'unused.txt').exists())

    def test_ignored_range_response_is_rejected_before_body_read(self):
        from vertfinder_pipeline import viewfinder

        response: Any = requests.Response()
        response.status_code = 200
        response._content = b''
        response._content_consumed = True
        with patch('vertfinder_pipeline.viewfinder.requests.get', return_value=response):
            reader = viewfinder.RemoteArchive('https://example.test/data.zip', 1000)
            with self.assertRaisesRegex(ValueError, 'Range|range'):
                reader.read(20)

    def test_get_validator_changes_are_rejected(self):
        from vertfinder_pipeline import viewfinder

        responses = []
        for first, etag in [(0, 'first'), (5, 'changed')]:
            response: Any = requests.Response()
            response.status_code = 206
            response.headers = {'Content-Range': f'bytes {first}-{first + 4}/10', 'ETag': etag}
            response._content = b'x' * 5
            response._content_consumed = True
            responses.append(response)
        reader = viewfinder.RemoteArchive('https://example.test/data.zip', 10)
        with patch('vertfinder_pipeline.viewfinder.requests.get', side_effect=responses) as get:
            self.assertEqual(reader.read(5), b'x' * 5)
            with self.assertRaisesRegex(ValueError, 'changed'):
                reader.read(5)
        self.assertNotIn('If-Match', get.call_args_list[0].kwargs['headers'])
        self.assertEqual(get.call_args_list[1].kwargs['headers']['If-Match'], 'first')

    def test_archive_grid_supports_northern_and_southern_tiles(self):
        from vertfinder_pipeline import viewfinder

        self.assertEqual(viewfinder.archive_name(51, -3), 'M30')
        self.assertEqual(viewfinder.archive_name(48, 2), 'M31')
        self.assertEqual(viewfinder.archive_name(-36, 174), 'SI60')
        self.assertEqual(viewfinder.archive_name(-32, 174), 'SH60')
