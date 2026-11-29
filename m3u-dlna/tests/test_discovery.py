import unittest
from unittest.mock import Mock, patch

import discovery

DEVICE_XML = b'''<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
    <friendlyName>TV Renderer</friendlyName>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
        <controlURL>/upnp/control/AVTransport1</controlURL>
      </service>
    </serviceList>
    <deviceList>
      <device>
        <friendlyName>Embedded Speaker</friendlyName>
        <serviceList>
          <service>
            <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
            <controlURL>http://192.168.1.5:9197/ctrl/embed</controlURL>
          </service>
        </serviceList>
      </device>
    </deviceList>
  </device>
</root>'''


class DescribeTest(unittest.TestCase):
    def test_root_and_embedded_devices(self):
        session = Mock()
        session.get.return_value = Mock(content=DEVICE_XML, raise_for_status=Mock())
        errors = []
        found = discovery.describe('http://192.168.1.5:9197/dmr', session, errors)
        self.assertEqual([d['name'] for d in found], ['TV Renderer', 'Embedded Speaker'])
        self.assertEqual(found[0]['control_url'], 'http://192.168.1.5:9197/upnp/control/AVTransport1')
        self.assertEqual(found[1]['control_url'], 'http://192.168.1.5:9197/ctrl/embed')
        self.assertFalse(errors)

    def test_unreachable_description_is_reported(self):
        session = Mock()
        session.get.side_effect = discovery.requests.RequestException('boom')
        errors = []
        self.assertEqual(discovery.describe('http://host/desc.xml', session, errors), [])
        self.assertEqual(errors, ['http://host/desc.xml: boom'])

    def test_device_without_av_transport_is_skipped(self):
        session = Mock()
        session.get.return_value = Mock(
            content=b'<root xmlns="urn:schemas-upnp-org:device-1-0"><device><friendlyName>X</friendlyName></device></root>',
            raise_for_status=Mock())
        errors = []
        self.assertEqual(discovery.describe('http://host/d.xml', session, errors), [])
        self.assertFalse(errors)


class ProtocolTest(unittest.TestCase):
    def test_search_message(self):
        message = discovery.search_message(discovery.RENDERER_ST).decode('ascii')
        self.assertTrue(message.startswith('M-SEARCH * HTTP/1.1\r\n'))
        self.assertIn('MAN: "ssdp:discover"', message)
        self.assertIn(f'ST: {discovery.RENDERER_ST}', message)
        self.assertTrue(message.endswith('\r\n\r\n'))

    def test_headers_are_case_insensitive(self):
        headers = discovery.parse_headers(
            'HTTP/1.1 200 OK\r\nLocation: http://x/d.xml\r\nUSN: uuid:1\r\nST: urn:y\r\n\r\nbody')
        self.assertEqual(headers['LOCATION'], 'http://x/d.xml')
        self.assertEqual(headers['USN'], 'uuid:1')

    def test_lan_filter(self):
        for ip in ('192.168.1.2', '10.0.0.5', '172.17.0.1'):
            self.assertTrue(discovery.is_lan_ip(ip), ip)
        for ip in ('127.0.0.1', '169.254.3.4', '0.0.0.0', '::1', 'abc', '999.1.1.1'):
            self.assertFalse(discovery.is_lan_ip(ip), ip)


class DiscoverTest(unittest.TestCase):
    def test_devices_are_deduplicated(self):
        responses = [{'LOCATION': 'http://a/d'}, {'LOCATION': 'http://a/d'}, {'LOCATION': 'http://b/d'}]
        diagnostics = dict(interfaces=['192.168.1.2'], sent=2, responses=3, errors=[])
        described = [[dict(name='One', control_url='http://a/ctrl', location='http://a/d')],
                     [dict(name='One again', control_url='http://a/ctrl', location='http://a/d')],
                     [dict(name='Two', control_url='http://b/ctrl', location='http://b/d')]]
        with patch.object(discovery, 'collect', return_value=(responses, diagnostics)):
            with patch.object(discovery, 'describe', side_effect=described):
                devices, result = discovery.discover()
        self.assertEqual([d['name'] for d in devices], ['One', 'Two'])
        self.assertEqual(result['devices'], 2)
        self.assertEqual(result['responses'], 3)
