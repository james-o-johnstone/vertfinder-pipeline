import hashlib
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
            'url': f'http://127.0.0.1:{server.server_port}/fixture-261014.osm.pbf',
            'bytes': len(self.body),
            'md5': hashlib.md5(self.body).hexdigest(),
        }
        self.output = self.root / 'inputs'

    def acquire(self):
        return osm_acquisition.acquire_source(self.source, self.output / 'fixture.osm.pbf', min_free_disk_gib=0)

    def test_download_records_header_timestamp(self):
        report = self.acquire()
        self.assertEqual(report['osm_timestamp'], TIMESTAMP)
        self.assertEqual(report['sha256'], hashlib.sha256(self.body).hexdigest())
        self.assertEqual(report['md5'], self.source['md5'])
        self.assertEqual(report['bytes'], len(self.body))
        self.assertEqual(sorted(path.name for path in self.output.iterdir()), ['fixture.osm.pbf'])

    def test_download_without_header_timestamp_records_none(self):
        pbf = self.root / 'bare.osm.pbf'
        with osmium.SimpleWriter(str(pbf)) as writer:
            writer.add_node(osmium.osm.mutable.Node(id=1, location=(1, 2)))
        self.body = pbf.read_bytes()
        self.source.update(bytes=len(self.body), md5=hashlib.md5(self.body).hexdigest())
        self.assertIsNone(self.acquire()['osm_timestamp'])

    def test_download_writes_named_output_and_resumes_partial(self):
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
        self.assertFalse((self.output / 'fixture.osm.pbf.partial').exists())

    def test_symlink_output_is_rejected_without_modifying_target(self):
        self.output.mkdir()
        target = self.root / 'keep'
        target.write_bytes(b'keep')
        (self.output / 'fixture.osm.pbf.partial').symlink_to(target)
        with self.assertRaises(ValueError):
            self.acquire()
        self.assertEqual(target.read_bytes(), b'keep')
