import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import osmium

from vertfinder_pipeline import osm_acquisition

TIMESTAMP = '2026-10-14T20:21:12Z'


class AcquisitionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        pbf = self.root / 'fixture.osm.pbf'
        header = osmium.io.Header()
        header.set('osmosis_replication_timestamp', TIMESTAMP)
        with osmium.SimpleWriter(str(pbf), header=header) as writer:
            writer.add_node(osmium.osm.mutable.Node(id=1, location=(1, 2)))
        self.body = pbf.read_bytes()
        self.mode = 'range'
        self.requests: list[Any] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                start = int(self.headers.get('Range', 'bytes=0-').split('=')[1].split('-')[0])
                owner.requests.append(start)
                if owner.mode == 'ignore':
                    start = 0
                self.send_response(206 if start else 200)
                if start:
                    first = start + 1 if owner.mode == 'bad-range' else start
                    self.send_header('Content-Range', f'bytes {first}-{len(owner.body) - 1}/{len(owner.body)}')
                self.send_header('Content-Length', str(len(owner.body) - start))
                self.end_headers()
                if owner.mode == 'disconnect' and len(owner.requests) == 1:
                    self.wfile.write(owner.body[:65536])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(owner.body[start:])

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.source = {
            'id': 'fixture',
            'url': f'http://127.0.0.1:{server.server_port}/fixture-261014.osm.pbf',
            'bytes': len(self.body),
            'md5': hashlib.md5(self.body).hexdigest(),
        }
        self.output = self.root / 'inputs'

    def acquire(self, timestamp=TIMESTAMP):
        return osm_acquisition.acquire_source(self.source, self.output, timestamp, min_free_disk_gib=0)

    def test_verified_content_and_actual_header_are_recorded(self):
        report = self.acquire()
        self.assertEqual((self.output / 'fixture.osm.pbf').read_bytes(), self.body)
        self.assertEqual(report['osm_timestamp'], TIMESTAMP)
        self.assertEqual(report['sha256'], hashlib.sha256(self.body).hexdigest())
        self.assertEqual(report['status'], 'completed')

    def test_partial_download_resumes_without_duplicating_bytes(self):
        self.output.mkdir()
        (self.output / 'fixture.osm.pbf.partial').write_bytes(self.body[:53])
        self.acquire()
        self.assertEqual(self.requests, [53])
        self.assertEqual((self.output / 'fixture.osm.pbf').read_bytes(), self.body)

    def test_ignored_range_restarts_instead_of_appending(self):
        self.output.mkdir()
        (self.output / 'fixture.osm.pbf.partial').write_bytes(self.body[:53])
        self.mode = 'ignore'
        self.acquire()
        self.assertEqual((self.output / 'fixture.osm.pbf').read_bytes(), self.body)

    def test_interrupted_stream_retries_from_the_last_written_chunk(self):
        pbf = self.root / 'large.osm.pbf'
        header = osmium.io.Header()
        header.set('osmosis_replication_timestamp', TIMESTAMP)
        with osmium.SimpleWriter(str(pbf), header=header) as writer:
            for identifier in range(1, 2501):
                writer.add_node(
                    osmium.osm.mutable.Node(id=identifier, location=(1, 2), tags={'noise': os.urandom(64).hex()})
                )
        self.body = pbf.read_bytes()
        self.source.update(bytes=len(self.body), md5=hashlib.md5(self.body).hexdigest())
        self.mode = 'disconnect'
        self.acquire()
        self.assertEqual(self.requests, [0, 65536])
        self.assertEqual((self.output / 'fixture.osm.pbf').read_bytes(), self.body)

    def test_malformed_range_is_not_promoted(self):
        self.output.mkdir()
        (self.output / 'fixture.osm.pbf.partial').write_bytes(self.body[:53])
        self.mode = 'bad-range'
        with self.assertRaisesRegex(ValueError, '[Rr]ange'):
            self.acquire()
        self.assertFalse((self.output / 'fixture.osm.pbf').exists())

    def test_checksum_or_timestamp_mismatch_is_not_promoted(self):
        self.source['md5'] = '0' * 32
        with self.assertRaisesRegex(ValueError, 'MD5'):
            self.acquire()
        self.assertFalse((self.output / 'fixture.osm.pbf').exists())
        self.source['md5'] = hashlib.md5(self.body).hexdigest()
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            self.acquire('2026-10-13T20:21:12Z')
        self.assertFalse((self.output / 'fixture.osm.pbf').exists())

    def test_reuse_revalidates_bytes_and_repairs_missing_report(self):
        self.acquire()
        (self.output / 'fixture.report.json').unlink()
        report = self.acquire()
        self.assertEqual(report['status'], 'reused')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads((self.output / 'fixture.report.json').read_text())['osm_timestamp'], TIMESTAMP)
        (self.output / 'fixture.osm.pbf').write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            self.acquire()
        self.assertEqual((self.output / 'fixture.osm.pbf').read_bytes(), b'corrupt')

    def test_symlink_output_is_rejected_without_modifying_target(self):
        self.output.mkdir()
        target = self.root / 'keep'
        target.write_bytes(b'keep')
        (self.output / 'fixture.osm.pbf.partial').symlink_to(target)
        with self.assertRaises(ValueError):
            self.acquire()
        self.assertEqual(target.read_bytes(), b'keep')

    def test_manifest_cannot_be_overwritten_by_its_own_report(self):
        self.output.mkdir()
        manifest = self.output / 'fixture.report.json'
        config = {
            'version': 1,
            'output_root': '.',
            'expected_timestamp': TIMESTAMP,
            'min_free_disk_gib': 0,
            'sources': [self.source],
        }
        manifest.write_text(json.dumps(config))
        before = manifest.read_bytes()
        with self.assertRaisesRegex(ValueError, '[Mm]anifest'):
            osm_acquisition.acquire_manifest(manifest)
        self.assertEqual(manifest.read_bytes(), before)
