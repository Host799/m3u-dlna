import io
import os
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import healthcheck
import media
from settings import DEFAULT_HTTP_PORT, http_port


class FakeResponse(io.BytesIO):
    status = 200


class PortSettingsTest(unittest.TestCase):
    def test_port_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(http_port(), DEFAULT_HTTP_PORT)
        with patch.dict(os.environ, {'PORT': '9090'}):
            self.assertEqual(http_port(), 9090)

    def test_invalid_ports_are_rejected(self):
        for value in ('', '0', '-1', '65536', '80.5', 'abc'):
            with self.subTest(value=value), patch.dict(os.environ, {'PORT': value}):
                with self.assertRaisesRegex(ValueError, 'PORT'):
                    http_port()

    def test_healthcheck_uses_configured_port(self):
        for payload, expected in ((b'{"ok": true}', 0), (b'{"ok": false}', 1), (b'[]', 1), (b'bad JSON', 1)):
            with self.subTest(payload=payload), patch.dict(os.environ, {'PORT': '9090'}):
                with patch.object(healthcheck, 'build_opener') as build:
                    with FakeResponse(payload) as response:
                        build.return_value.open.return_value = response
                        self.assertEqual(healthcheck.main(), expected)
                    build.return_value.open.assert_called_once_with('http://127.0.0.1:9090/health', timeout=2)

    def test_http_and_dlna_use_same_port(self):
        port = http_port()
        self.assertEqual(media.dlna.HTTP_PORT, port)
        self.assertEqual(urlsplit(media.dlna.BASE_URL).port, port)
        with patch.object(media.threading, 'Thread'), patch.object(media.app, 'run') as run:
            media.main()
            run.assert_called_once_with(host='0.0.0.0', port=port, threaded=True, use_reloader=False)

        sock = Mock()
        media.dlna.ssdp_notify(sock)
        media.dlna.ssdp_respond(sock, 'M-SEARCH * HTTP/1.1\r\nST: ssdp:all\r\n\r\n', ('192.168.1.2', 1901))
        location = f'LOCATION: {media.dlna.BASE_URL}/dlna/device.xml\r\n'.encode()
        self.assertEqual(sock.sendto.call_count, 10)
        for call in sock.sendto.call_args_list:
            self.assertIn(location, call.args[0])
        self.assertEqual(media.dlna.SSDP_ADDR[1], 1900)
        self.assertEqual(urlsplit(media.stream_url('example')).port, port)
