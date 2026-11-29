import json
import os
import socket
import threading
import time
import uuid
from xml.sax.saxutils import escape

import requests
from flask import Blueprint, Response, abort, jsonify, request

from discovery import SSDP_ADDR
from hls import HLSError, HLSStream
from settings import http_port

HTTP_PORT = http_port()
SERVER_NAME = os.getenv('DLNA_NAME', 'M3U Radio')
DEVICE_UUID = str(uuid.uuid4())
DEVICE_TYPE = 'urn:schemas-upnp-org:device:MediaServer:1'
CDS = 'urn:schemas-upnp-org:service:ContentDirectory:1'
CM = 'urn:schemas-upnp-org:service:ConnectionManager:1'
AVT = 'urn:schemas-upnp-org:service:AVTransport:1'
DIDL_NS = ('xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
           'xmlns:dc="http://purl.org/dc/elements/1.1/" '
           'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"')
SSDP_SERVER = 'Linux/3.0 UPnP/1.0 M3URadio/1.0'

bp = Blueprint('dlna', __name__)
stations = {}
stations_lock = threading.Lock()
STATE_FILE = os.getenv('STATE_FILE', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stations.json'))


def detect_local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(('8.8.8.8', 80))
            return sock.getsockname()[0]
    except OSError:
        return '127.0.0.1'


LOCAL_IP = os.getenv('LOCAL_IP') or detect_local_ip()
BASE_URL = f'http://{LOCAL_IP}:{HTTP_PORT}'


def save_stations():
    """Атомарная запись под stations_lock."""
    tmp = STATE_FILE + '.tmp'
    os.makedirs(os.path.dirname(os.path.abspath(STATE_FILE)), exist_ok=True)
    with open(tmp, 'w', encoding='utf-8') as file:
        json.dump(list(stations.values()), file, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def load_stations():
    try:
        with open(STATE_FILE, encoding='utf-8') as file:
            items = {item['id']: item for item in json.load(file)}
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'[state] не удалось прочитать {STATE_FILE}: {error}')
        return
    with stations_lock:
        stations.update(items)
    print(f'[state] загружено записей: {len(items)}')


load_stations()


DEVICE_XML = f"""<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>{DEVICE_TYPE}</deviceType>
    <friendlyName>{escape(SERVER_NAME)}</friendlyName>
    <manufacturer>m3u-dlna</manufacturer>
    <modelName>M3U Radio Server</modelName>
    <UDN>uuid:{DEVICE_UUID}</UDN>
    <dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>
    <serviceList>
      <service>
        <serviceType>{CDS}</serviceType>
        <serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>
        <SCPDURL>/dlna/cds.xml</SCPDURL>
        <controlURL>/dlna/cds/control</controlURL>
        <eventSubURL>/dlna/cds/event</eventSubURL>
      </service>
      <service>
        <serviceType>{CM}</serviceType>
        <serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>
        <SCPDURL>/dlna/cm.xml</SCPDURL>
        <controlURL>/dlna/cm/control</controlURL>
        <eventSubURL>/dlna/cm/event</eventSubURL>
      </service>
    </serviceList>
  </device>
</root>"""

CDS_SCPD = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <actionList>
    <action><name>Browse</name><argumentList>
      <argument><name>ObjectID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_ObjectID</relatedStateVariable></argument>
      <argument><name>BrowseFlag</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_BrowseFlag</relatedStateVariable></argument>
      <argument><name>Filter</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Filter</relatedStateVariable></argument>
      <argument><name>StartingIndex</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Index</relatedStateVariable></argument>
      <argument><name>RequestedCount</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
      <argument><name>SortCriteria</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SortCriteria</relatedStateVariable></argument>
      <argument><name>Result</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Result</relatedStateVariable></argument>
      <argument><name>NumberReturned</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
      <argument><name>TotalMatches</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
      <argument><name>UpdateID</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_UpdateID</relatedStateVariable></argument>
    </argumentList></action>
    <action><name>GetSystemUpdateID</name><argumentList>
      <argument><name>Id</name><direction>out</direction><relatedStateVariable>SystemUpdateID</relatedStateVariable></argument>
    </argumentList></action>
    <action><name>GetSearchCapabilities</name><argumentList>
      <argument><name>SearchCaps</name><direction>out</direction><relatedStateVariable>SearchCapabilities</relatedStateVariable></argument>
    </argumentList></action>
    <action><name>GetSortCapabilities</name><argumentList>
      <argument><name>SortCaps</name><direction>out</direction><relatedStateVariable>SortCapabilities</relatedStateVariable></argument>
    </argumentList></action>
  </actionList>
  <serviceStateTable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_ObjectID</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_BrowseFlag</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Filter</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_SortCriteria</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Result</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Index</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Count</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_UpdateID</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="yes"><name>SystemUpdateID</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SearchCapabilities</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SortCapabilities</name><dataType>string</dataType></stateVariable>
  </serviceStateTable>
</scpd>"""

CM_SCPD = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <actionList>
    <action><name>GetProtocolInfo</name><argumentList>
      <argument><name>Source</name><direction>out</direction><relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument>
      <argument><name>Sink</name><direction>out</direction><relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument>
    </argumentList></action>
  </actionList>
  <serviceStateTable>
    <stateVariable sendEvents="yes"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="yes"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable>
  </serviceStateTable>
</scpd>"""


def xml_response(xml, status=200):
    return Response(xml, status=status, content_type='text/xml; charset=utf-8')


@bp.get('/dlna/device.xml')
def device_description():
    return xml_response(DEVICE_XML)


@bp.get('/dlna/cds.xml')
def content_directory_description():
    return xml_response(CDS_SCPD)


@bp.get('/dlna/cm.xml')
def connection_manager_description():
    return xml_response(CM_SCPD)


def soap_action():
    return request.headers.get('SOAPACTION', '').strip('"').rpartition('#')[2]


def soap_response(action, service, inner):
    return xml_response(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action}Response xmlns:u="{service}">{inner}'
        f'</u:{action}Response></s:Body></s:Envelope>'
    )


def didl_document(inner):
    return f'<DIDL-Lite {DIDL_NS}>{inner}</DIDL-Lite>'


@bp.post('/dlna/cm/control')
def connection_manager_control():
    action = soap_action()
    if action != 'GetProtocolInfo':
        abort(500)
    return soap_response(action, CM, '<Source></Source><Sink>http-get:*:audio/mpeg:*,http-get:*:*:*</Sink>')


@bp.route('/dlna/cds/event', methods=['SUBSCRIBE', 'UNSUBSCRIBE'])
@bp.route('/dlna/cm/event', methods=['SUBSCRIBE', 'UNSUBSCRIBE'])
def dlna_event():
    return Response(status=200)


def ssdp_targets():
    base = f'uuid:{DEVICE_UUID}'
    targets = ('upnp:rootdevice', base, DEVICE_TYPE, CDS, CM)
    return [(target, base if target == base else f'{base}::{target}') for target in targets]


def ssdp_notify(sock, nts='ssdp:alive'):
    for nt, usn in ssdp_targets():
        message = ('NOTIFY * HTTP/1.1\r\n'
                   f'HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}\r\n'
                   'CACHE-CONTROL: max-age=1800\r\n'
                   f'LOCATION: {BASE_URL}/dlna/device.xml\r\n'
                   f'NT: {nt}\r\nNTS: {nts}\r\n'
                   f'SERVER: {SSDP_SERVER}\r\nUSN: {usn}\r\n\r\n')
        sock.sendto(message.encode(), SSDP_ADDR)


def ssdp_respond(sock, data, addr):
    st = next((line[3:].strip() for line in data.splitlines() if line.upper().startswith('ST:')), '')
    for nt, usn in ssdp_targets():
        if st in ('ssdp:all', nt):
            response = ('HTTP/1.1 200 OK\r\n'
                        'CACHE-CONTROL: max-age=1800\r\n'
                        f'LOCATION: {BASE_URL}/dlna/device.xml\r\n'
                        f'SERVER: {SSDP_SERVER}\r\n'
                        f'ST: {nt}\r\nUSN: {usn}\r\nEXT:\r\n\r\n')
            sock.sendto(response.encode(), addr)


def ssdp_server():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(('', SSDP_ADDR[1]))
            local = socket.inet_aton(LOCAL_IP)
            membership = socket.inet_aton(SSDP_ADDR[0]) + local
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, local)
            sock.settimeout(1)
            print(f'[SSDP] {SERVER_NAME} ({BASE_URL})')
            next_notify = 0
            while True:
                now = time.monotonic()
                if now >= next_notify:
                    ssdp_notify(sock)
                    next_notify = now + 60
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                if data.startswith(b'M-SEARCH'):
                    ssdp_respond(sock, data.decode(errors='ignore'), addr)
    except OSError as error:
        print(f'[SSDP] обнаружение сервера недоступно: {error}')


def soap_call(control_url, service, action, args):
    body = ''.join(f'<{key}>{escape(str(value))}</{key}>' for key, value in args.items())
    envelope = ('<?xml version="1.0" encoding="utf-8"?>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                f'<s:Body><u:{action} xmlns:u="{service}">{body}</u:{action}>'
                '</s:Body></s:Envelope>')
    headers = {'Content-Type': 'text/xml; charset=utf-8', 'SOAPACTION': f'"{service}#{action}"'}
    with requests.post(control_url, data=envelope.encode(), headers=headers, timeout=10) as response:
        response.raise_for_status()


def stream_radio(item):
    upstream = None
    try:
        upstream = requests.get(item['url'], stream=True, timeout=(5, 15),
                                headers={'User-Agent': 'Mozilla/5.0', 'Icy-MetaData': '0'})
        upstream.raise_for_status()
        chunks = upstream.iter_content(chunk_size=8192)
        first = next(chunks, b'')
    except requests.RequestException:
        if upstream is not None:
            upstream.close()
        abort(502)

    if first.lstrip().startswith(b'#EXTM3U'):
        upstream.close()
        hls = HLSStream(item['url'])
        try:
            content_type = hls.open()
        except (requests.RequestException, HLSError, ValueError) as error:
            hls.session.close()
            return jsonify(error=f'Ошибка HLS: {error}'), 502
        response = Response(hls.chunks(), content_type=content_type)
        response.call_on_close(hls.session.close)
        return response

    def generate():
        if first:
            yield first
        yield from (chunk for chunk in chunks if chunk)

    response = Response(generate(), content_type=upstream.headers.get('Content-Type', 'audio/mpeg'))
    response.call_on_close(upstream.close)
    return response
